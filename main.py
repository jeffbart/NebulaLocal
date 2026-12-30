import asyncio
import os
import time
import logging
import uuid
import io
import aiofiles
import signal
import math
import re
import shutil
from datetime import datetime
from logging.handlers import RotatingFileHandler
from os import environ
from os.path import exists
from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client
from pyrogram import filters
from pyrogram.handlers import MessageHandler
from pyrogram.errors import FloodWait, RPCError

# Imports locais
from database import database_path
from ftp import Server, MongoDBUserManager, MongoDBPathIO
from ftp.common import DISK_SPACE_AVAILABLE, UPLOAD_QUEUE, ACTIVE_RECEIVES

if exists(".env"):
    from dotenv import load_dotenv
    load_dotenv()

# --- CARREGAMENTO DE CONFIGURAÇÕES DO .ENV ---
LOG_LEVEL = environ.get("LOG_LEVEL", "INFO")
CHUNK_SIZE_MB = int(environ.get("CHUNK_SIZE_MB", 64))
CHUNK_SIZE = CHUNK_SIZE_MB * 1024 * 1024
MAX_RETRIES = int(environ.get("MAX_RETRIES", 5))
UPLOAD_TIMEOUT = int(environ.get("UPLOAD_TIMEOUT_SECONDS", 600))
MAX_STAGING_AGE = int(environ.get("MAX_STAGING_AGE", 3600))
MAX_WORKERS = int(environ.get("MAX_WORKERS", 4))
MIN_FREE_DISK_GB = float(environ.get("MIN_FREE_DISK_GB", 20))
MIN_FREE_DISK_BYTES = int(MIN_FREE_DISK_GB * 1024 ** 3)

# Pasta espelhada pelo rclone (VFS cache) de onde os arquivos costumam ser
# arrastados até o Nebula. Uma vez enviado ao Telegram, a cópia em cache não
# tem mais utilidade e pode ser apagada para liberar espaço em disco.
RCLONE_CACHE_ROOT = environ.get("RCLONE_CACHE_ROOT", "").strip()

# Portas Passivas
PASSIVE_PORTS = None
pp_str = environ.get("PASSIVE_PORTS")
if pp_str and "-" in pp_str:
    try:
        start_p, end_p = map(int, pp_str.split("-"))
        PASSIVE_PORTS = range(start_p, end_p + 1)
    except: pass

# --- CONTROLE DE LOCKS (PROTEÇÃO) ---
# Conjunto para armazenar caminhos de arquivos que estão sendo enviados agora.
# O Garbage Collector NÃO pode tocar nestes arquivos.
ACTIVE_UPLOADS = set()

def protected_upload_paths(queue=UPLOAD_QUEUE):
    paths = set(ACTIVE_UPLOADS)
    paths.update(ACTIVE_RECEIVES)
    paths.update(
        task.get("path") for task in list(queue._queue) if task.get("path")
    )
    return {os.path.normcase(os.path.abspath(path)) for path in paths}

# --- LOGGING ---
log_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
log_handler = RotatingFileHandler('nebula.log', maxBytes=5*1024*1024, backupCount=2, encoding='utf-8')
log_handler.setFormatter(log_formatter)
console_handler = logging.StreamHandler()
console_handler.setFormatter(log_formatter)
logger = logging.getLogger("NebulaFTP")
logger.setLevel(getattr(logging, LOG_LEVEL.upper(), logging.INFO))
logger.addHandler(log_handler)
logger.addHandler(console_handler)

# O Pyrogram engole erros de conexao/upload via log.exception; sem este handler
# eles nunca chegam ao nebula.log.
pyrogram_logger = logging.getLogger("pyrogram")
pyrogram_logger.setLevel(logging.WARNING)
pyrogram_logger.addHandler(log_handler)

# --- MÉTRICAS ---
class Metrics:
    uploads_total = 0; uploads_failed = 0; bytes_uploaded = 0
    @classmethod
    def log_success(cls, size): cls.uploads_total += 1; cls.bytes_uploaded += size
    @classmethod
    def log_fail(cls): cls.uploads_failed += 1
    @classmethod
    def report(cls):
        mb = cls.bytes_uploaded / (1024*1024)
        logger.info(f"📊 Stats: ⬆️ {cls.uploads_total} uploads ({mb:.2f} MB) | ❌ {cls.uploads_failed} falhas")

def format_file_size(size_bytes):
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)} {unit}"
            formatted = f"{size:.2f}".rstrip("0").rstrip(".")
            return f"{formatted} {unit}"
        size /= 1024

def display_filename(filename):
    """Remove apenas o prefixo hexadecimal interno criado no staging."""
    return re.sub(r"^[0-9a-fA-F]{32}_", "", filename, count=1)

def display_destination(parent):
    """Convert an internal /login/path into the path shown by the FTP client."""
    parts = [part for part in str(parent).replace("\\", "/").split("/") if part]
    visible_parts = parts[1:] if parts else []
    if not visible_parts:
        return "/"
    return "/" + "/".join(visible_parts) + "/"

def is_watcher_candidate(filename):
    """Return False for files managed internally by an FTP transfer."""
    if filename.endswith((".partial", ".ftpready")):
        return False
    return re.match(r"^[0-9a-fA-F]{32}_", filename) is None

def resolve_rclone_cache_path(parent, filename, cache_root=None):
    """Map a Nebula destination back to its mirrored file in the rclone VFS cache.

    Uploads in this deployment are dragged from an rclone-mounted remote whose
    folder structure is mirrored 1:1 into the Nebula destination path, so the
    same relative path resolves the cached source file. Returns None when the
    feature is disabled or the resolved path would escape the cache root.
    """
    root = cache_root if cache_root is not None else RCLONE_CACHE_ROOT
    if not root:
        return None
    relative = (display_destination(parent) + display_filename(filename)).lstrip("/")
    if not relative:
        return None
    root = os.path.normpath(os.path.abspath(root))
    candidate = os.path.normpath(os.path.join(root, relative))
    if candidate == root or os.path.commonpath([root, candidate]) != root:
        return None
    return candidate

def cleanup_rclone_cache_entry(parent, filename, cache_root=None):
    """Delete the mirrored rclone cache file for a completed upload, if any."""
    candidate = resolve_rclone_cache_path(parent, filename, cache_root)
    if not candidate or not os.path.isfile(candidate):
        return False
    try:
        os.remove(candidate)
    except OSError as exc:
        logger.warning(f"⚠️ Falha ao remover cache rclone {candidate}: {exc}")
        return False
    logger.info(f"🧹 Cache rclone liberado: {candidate}")

    root = os.path.normpath(os.path.abspath(cache_root if cache_root is not None else RCLONE_CACHE_ROOT))
    directory = os.path.dirname(candidate)
    while os.path.normcase(directory) != os.path.normcase(root):
        try:
            os.rmdir(directory)
        except OSError:
            break
        directory = os.path.dirname(directory)
    return True

async def reconcile_rclone_cache(mongo):
    """One-time sweep that clears rclone cache leftovers from prior uploads.

    Runs once per database (tracked via a marker file next to the SQLite
    file); afterwards, cleanup happens incrementally as each upload finishes.
    """
    if not RCLONE_CACHE_ROOT:
        return
    marker = database_path().parent / ".rclone_cache_reconciled"
    if marker.exists():
        return

    logger.info("🧹 Verificando cache rclone de uploads concluídos anteriormente...")
    cleaned = 0
    async for document in mongo.files.find({"status": {"$in": ["completed"]}}):
        if cleanup_rclone_cache_entry(document.get("parent"), document.get("name")):
            cleaned += 1

    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(int(time.time())), encoding="utf-8")
    logger.info(f"🧹 Cache rclone: {cleaned} arquivo(s) removido(s) na verificação inicial.")

async def disk_space_monitor(staging_dir="staging"):
    """Pause FTP writes while free space is below the configured reserve."""
    os.makedirs(staging_dir, exist_ok=True)
    paused = False
    while True:
        try:
            free = shutil.disk_usage(os.path.abspath(staging_dir)).free
            should_pause = free < MIN_FREE_DISK_BYTES
            if should_pause:
                DISK_SPACE_AVAILABLE.clear()
                if not paused:
                    logger.warning(
                        "Espaco livre abaixo de %.2f GB; recebimento FTP pausado (livre: %s).",
                        MIN_FREE_DISK_GB, format_file_size(free),
                    )
            else:
                DISK_SPACE_AVAILABLE.set()
                if paused:
                    logger.info("Espaco recuperado (%s); recebimento FTP retomado.", format_file_size(free))
            paused = should_pause
        except Exception as exc:
            logger.error("Falha ao verificar espaco em disco: %s", exc)
        await asyncio.sleep(2)

async def _documents_by_status(mongo, statuses):
    documents = []
    async for document in mongo.files.find({"status": {"$in": list(statuses)}}):
        documents.append(document)
    return documents

async def restore_pending_uploads(mongo, queue=UPLOAD_QUEUE):
    """Rebuild the in-memory queue from durable SQLite records after restart."""
    pending = await _documents_by_status(mongo, ("staging", "uploading"))
    queued_keys = {
        (task.get("parent"), task.get("filename"))
        for task in list(queue._queue)
    }
    restored = 0
    missing = 0

    for document in pending:
        key = (document.get("parent"), document.get("name"))
        if key in queued_keys:
            continue

        local_path = document.get("local_path")
        if not local_path or not os.path.isfile(local_path):
            missing += 1
            await mongo.files.update_one(
                {"_id": document["_id"]},
                {"$set": {"status": "failed"}},
            )
            continue

        if local_path.endswith((".partial", ".ftpready")):
            continue

        await queue.put({
            "path": local_path,
            "filename": document["name"],
            "parent": document["parent"],
            "size": int(document.get("size") or os.path.getsize(local_path)),
        })
        queued_keys.add(key)
        restored += 1

    logger.info(
        "Fila restaurada do SQLite: %d upload(s); %d arquivo(s) ausente(s).",
        restored,
        missing,
    )
    return restored, missing

def _upload_line(document):
    name = display_filename(document.get("name", "arquivo sem nome"))
    return f"- {name} ({format_file_size(document.get('size') or 0)})"

def format_queue_report(queued, processing, waiting, failed):
    lines = ["📋 Fila do NebulaFTP"]

    def add_section(icon, title, documents, show_progress=False):
        if not documents:
            return
        lines.extend(("", f"{icon} {title} ({len(documents)})"))
        for index, document in enumerate(documents, 1):
            name = display_filename(document.get("name", "arquivo sem nome"))
            total_size = int(document.get("size") or 0)
            lines.append(f"{index}. {name}")
            if show_progress:
                uploaded_size = min(
                    total_size,
                    sum(int(part.get("file_size") or 0) for part in document.get("parts") or []),
                )
                lines.append(
                    f"— {format_file_size(uploaded_size)} de {format_file_size(total_size)}"
                )
            else:
                lines.append(f"— {format_file_size(total_size)}")

    add_section("📥", "Na fila", queued)
    add_section("📤", "Em processamento", processing, show_progress=True)
    add_section("⏳", "Aguardando", waiting)
    add_section("❌", "Com falha", failed)
    if not (queued or processing or waiting or failed):
        lines.extend(("", "— Nenhum upload na fila"))
    return "\n".join(lines)

async def resolve_target_root(mongo):
    """Return the internal root path of the single FTP user ("/<login>")."""
    user = await mongo.users.find_one({})
    return f"/{user['login']}" if user else "/"

def format_detail_report(title, entries):
    lines = [f"📂 {title}"]
    if not entries:
        lines.extend(("", "— Pasta vazia"))
        return "\n".join(lines)

    folders = [entry for entry in entries if entry["type"] == "dir"]
    files = [entry for entry in entries if entry["type"] == "file"]

    if folders:
        lines.extend(("", f"📁 Pastas ({len(folders)})"))
        for entry in sorted(folders, key=lambda e: e["size"], reverse=True):
            lines.append(
                f"- {entry['name']}/ — {format_file_size(entry['size'])} "
                f"({entry['file_count']} arquivo(s))"
            )

    if files:
        lines.extend(("", f"📄 Arquivos ({len(files)})"))
        for entry in sorted(files, key=lambda e: e["size"], reverse=True):
            suffix = "" if entry.get("status") == "completed" else f" [{entry.get('status')}]"
            lines.append(
                f"- {display_filename(entry['name'])} — {format_file_size(entry['size'])}{suffix}"
            )

    return "\n".join(lines)

async def register_bot_commands(bot, mongo):
    async def queue_command(_, message):
        try:
            await message.delete()
        except Exception as exc:
            logger.debug("Nao foi possivel apagar o comando /queue: %s", exc)

        processing = await _documents_by_status(mongo, ("uploading",))
        staging = await _documents_by_status(mongo, ("staging",))
        failed = await _documents_by_status(mongo, ("failed",))

        queued_keys = {
            (task.get("parent"), task.get("filename"))
            for task in list(UPLOAD_QUEUE._queue)
        }
        queued = [
            document for document in staging
            if (document.get("parent"), document.get("name")) in queued_keys
        ]
        waiting = [
            document for document in staging
            if (document.get("parent"), document.get("name")) not in queued_keys
        ]

        report = format_queue_report(queued, processing, waiting, failed)
        for start in range(0, len(report), 4000):
            await message.reply_text(report[start:start + 4000])

    async def fetch_command(_, message):
        failed = await _documents_by_status(mongo, ("failed",))
        if not failed:
            await message.reply_text("Nenhum upload com falha.")
            return
        text = "\n".join(["Relatorio completo de uploads com falha", ""] + [
            _upload_line(document) for document in failed
        ])
        for start in range(0, len(text), 4000):
            await message.reply_text(text[start:start + 4000])

    async def clearfailed_command(_, message):
        command = (message.text or "").strip().split(maxsplit=1)
        if len(command) < 2 or command[1].casefold() != "confirmar":
            await message.reply_text(
                "Aviso: esta acao remove todos os uploads com falha e seus arquivos locais.\n"
                "Use /clearfailed confirmar para continuar."
            )
            return
        failed = await _documents_by_status(mongo, ("failed",))
        removed = 0
        for document in failed:
            local_path = document.get("local_path")
            if local_path and local_path not in ACTIVE_UPLOADS and os.path.isfile(local_path):
                try:
                    os.remove(local_path)
                except OSError as exc:
                    logger.error("Nao foi possivel remover %s: %s", local_path, exc)
                    continue
            await mongo.files.delete_one({"_id": document["_id"]})
            removed += 1
        await message.reply_text(f"Uploads com falha removidos: {removed}.")

    async def clean_command(_, message):
        command = (message.text or "").strip().split(maxsplit=1)
        if len(command) < 2 or command[1].casefold() != "confirmar":
            await message.reply_text(
                "Aviso: esta acao remove do disco (se existir) e do SQLite todos "
                "os uploads com falha.\n"
                "Use /clean confirmar para continuar."
            )
            return

        failed = await _documents_by_status(mongo, ("failed",))
        if not failed:
            await message.reply_text("Nenhum upload com falha para limpar.")
            return

        lines = ["🧹 Limpeza de uploads com falha", ""]
        removed_disk = removed_sqlite = 0
        for index, document in enumerate(failed, 1):
            name = display_filename(document.get("name", "arquivo sem nome"))
            local_path = document.get("local_path")

            if local_path and local_path in ACTIVE_UPLOADS:
                disk_status = "em uso, nao removido"
            elif local_path and os.path.isfile(local_path):
                try:
                    os.remove(local_path)
                    disk_status = "removido"
                    removed_disk += 1
                except OSError as exc:
                    disk_status = f"erro ao remover ({exc})"
                    logger.error("Nao foi possivel remover %s: %s", local_path, exc)
            else:
                disk_status = "nao havia arquivo local"

            await mongo.files.delete_one({"_id": document["_id"]})
            still_present = await mongo.files.find_one({"_id": document["_id"]})
            if still_present is None:
                sqlite_status = "removido"
                removed_sqlite += 1
            else:
                sqlite_status = "ainda presente"

            lines.append(f"{index}. {name}")
            lines.append(f"— disco: {disk_status} | sqlite: {sqlite_status}")

        lines.extend((
            "",
            f"Total: {len(failed)} | disco removido: {removed_disk} | "
            f"sqlite removido: {removed_sqlite}",
        ))
        report = "\n".join(lines)
        for start in range(0, len(report), 4000):
            await message.reply_text(report[start:start + 4000])

    async def resume_command(_, message):
        stats = await mongo.files.stats()
        text = (
            "📊 Resumo do NebulaFTP\n\n"
            f"📥 Arquivos na fila: {stats['queued_files']}\n"
            f"📁 Pastas no Telegram: {stats['folders']}\n"
            f"📄 Arquivos no Telegram: {stats['files']}\n"
            f"💾 Espaço ocupado no Telegram: {format_file_size(stats['total_size'])}"
        )
        await message.reply_text(text)

    async def detail_command(_, message):
        command = (message.text or "").strip().split(maxsplit=1)
        sub_path = command[1].strip().strip("/") if len(command) > 1 else ""

        current_path = await resolve_target_root(mongo)
        parts = [part for part in sub_path.split("/") if part]
        for part in parts:
            node = await mongo.files.find_one({"name": part, "parent": current_path})
            if not node or node.get("type") != "dir":
                await message.reply_text(f"Pasta não encontrada: {sub_path}")
                return
            current_path = f"{current_path}/{part}"

        entries = await mongo.files.folder_report(current_path)
        report = format_detail_report(sub_path or "/", entries)
        for start in range(0, len(report), 4000):
            await message.reply_text(report[start:start + 4000])

    async def help_command(_, message):
        await message.reply_text(
            "/queue — Mostra uploads em processamento, aguardando e com falha.\n\n"
            "/fetch — Envia um relatório completo dos uploads com falha.\n\n"
            "/resume — Mostra um resumo: arquivos na fila, pastas e arquivos no Telegram e espaço ocupado.\n\n"
            "/detail — Mostra o tamanho de cada pasta a partir da raiz.\n"
            "/detail <pasta> — Mostra o tamanho das pastas e arquivos dentro de <pasta>.\n"
            "/detail <pasta>/<subpasta> — Mostra os detalhes dentro da subpasta.\n\n"
            "/clearfailed — Mostra o aviso de limpeza.\n"
            "/clearfailed confirmar — Remove todos os uploads com falha.\n\n"
            "/clean — Mostra o aviso de limpeza.\n"
            "/clean confirmar — Remove uploads com falha do disco e do SQLite, "
            "reportando item a item se cada um saiu do SQLite.\n\n"
            "/help — Mostra estas instruções."
        )

    bot.add_handler(MessageHandler(queue_command, filters.command("queue")))
    bot.add_handler(MessageHandler(fetch_command, filters.command("fetch")))
    bot.add_handler(MessageHandler(resume_command, filters.command("resume")))
    bot.add_handler(MessageHandler(detail_command, filters.command("detail")))
    bot.add_handler(MessageHandler(clearfailed_command, filters.command("clearfailed")))
    bot.add_handler(MessageHandler(clean_command, filters.command("clean")))
    bot.add_handler(MessageHandler(help_command, filters.command("help")))

def enable_utf8_ftp_commands(server):
    """Advertise the UTF-8 encoding already used by the FTP control/data streams."""
    async def feat_command(connection, rest):
        connection.response("211", ("Features", "UTF8", "End"), True)
        return True

    async def opts_command(connection, rest):
        if rest.strip().casefold() == "utf8 on":
            connection.response("200", "UTF8 enabled")
        else:
            connection.response("501", "Only OPTS UTF8 ON is supported")
        return True

    server.commands_mapping["feat"] = feat_command
    server.commands_mapping["opts"] = opts_command

async def stats_reporter():
    while True: await asyncio.sleep(300); Metrics.report()

async def setup_database_indexes(mongo):
    logger.info("🔧 Verificando índices do Banco de Dados...")
    try:
        await mongo.files.create_index([("parent", 1), ("name", 1)], unique=True)
        await mongo.files.create_index("parent")
        await mongo.files.create_index("uploadId", sparse=True)
        await mongo.files.create_index("uploaded_at")
        await mongo.files.create_index("status")
        logger.info("✅ Índices verificados.")
    except Exception as e: logger.warning(f"⚠️ Aviso índices: {e}")

async def garbage_collector():
    logger.info(f"🧹 Garbage Collector Iniciado (Max Age: {MAX_STAGING_AGE}s)")
    staging_dir = "staging"
    while True:
        try:
            now = time.time()
            protected_paths = protected_upload_paths()
            if os.path.exists(staging_dir):
                for root, dirs, files in os.walk(staging_dir):
                    for f in files:
                        fp = os.path.join(root, f)

                        # --- PROTEÇÃO CRÍTICA ---
                        # Se o arquivo estiver sendo recebido (PUT) ou enviado
                        # ao Telegram agora, PULA. Note que arquivos internos
                        # do FTP (prefixo hex) NAO sao mais excluidos aqui: um
                        # recebimento abortado antes de terminar nunca chega a
                        # ser registrado no banco, entao essa varredura por
                        # idade e a UNICA forma de recuperar o espaco.
                        if os.path.normcase(os.path.abspath(fp)) in protected_paths:
                            continue
                        # ------------------------

                        if now - os.path.getmtime(fp) > MAX_STAGING_AGE:
                            try:
                                os.remove(fp)
                                logger.warning(f"🧹 GC: Lixo removido: {f}")
                            except Exception as e:
                                logger.error(f"❌ GC Erro {f}: {e}")
        except Exception as e: logger.error(f"❌ GC Falha Geral: {e}")
        await asyncio.sleep(600)

async def folder_watcher(mongo):
    """
    Vigia a pasta 'staging' RECURSIVAMENTE.
    Mapeia arquivos para a PASTA DO UTILIZADOR.
    """
    logger.info("👀 Folder Watcher Iniciado")
    staging_dir = "staging"
    if not os.path.exists(staging_dir): os.makedirs(staging_dir)

    target_root = "/"
    try:
        user = await mongo.users.find_one({})
        if user:
            target_root = f"/{user['login']}"
            logger.info(f"🎯 Modo MonoBot: Arquivos de staging irão para: {target_root}")
        else:
            logger.warning("⚠️ Nenhum utilizador encontrado no DB. Arquivos irão para a Raiz '/'.")
    except Exception as e:
        logger.error(f"❌ Erro ao buscar utilizador: {e}")

    while True:
        try:
            for root, dirs, files in os.walk(staging_dir):
                for f in files:
                    # Arquivos internos do FTP sao enfileirados pelo proprio
                    # fluxo somente depois que a transferencia termina.
                    if not is_watcher_candidate(f): continue
                    fp = os.path.join(root, f)

                    if not os.path.isfile(fp): continue

                    # Ignora se já estiver sendo enviado (evita duplicar na fila)
                    if fp in ACTIVE_UPLOADS: continue

                    size_t1 = os.path.getsize(fp)
                    if size_t1 == 0: continue

                    rel_dir = os.path.relpath(root, staging_dir)

                    if rel_dir == ".":
                        parent_path = target_root
                    else:
                        normalized_rel = rel_dir.replace(os.sep, "/")
                        if target_root == "/": parent_path = f"/{normalized_rel}"
                        else: parent_path = f"{target_root}/{normalized_rel}"

                    doc = await mongo.files.find_one({"name": f, "parent": parent_path})

                    if not doc:
                        await asyncio.sleep(2)
                        if os.path.getsize(fp) != size_t1: continue

                        logger.info(f"👀 Detectado: {f} -> {parent_path}")

                        if parent_path != "/":
                            parts = parent_path.strip("/").split("/")
                            current_parent = "/"
                            for part in parts:
                                await mongo.files.update_one(
                                    {"name": part, "parent": current_parent},
                                    {"$setOnInsert": {"type": "dir", "ctime": int(time.time()), "mtime": int(time.time()), "size": 0}},
                                    upsert=True
                                )
                                if current_parent == "/": current_parent = "/" + part
                                else: current_parent = f"{current_parent}/{part}"

                        file_doc = {
                            "type": "file", "name": f, "parent": parent_path, "size": size_t1,
                            "status": "staging", "local_path": fp,
                            "mtime": int(time.time()), "ctime": int(time.time()), "parts": []
                        }

                        try:
                            await mongo.files.insert_one(file_doc)
                            await UPLOAD_QUEUE.put({
                                "path": fp, "filename": f, "parent": parent_path, "size": size_t1
                            })
                            logger.info(f"📤 Enfileirado: {f}")
                        except Exception as e:
                            logger.warning(f"⚠️ Erro registro {f}: {e}")

        except Exception as e:
            logger.error(f"❌ Erro Watcher: {e}")

        await asyncio.sleep(5)

async def telegram_call(coro, timeout):
    """Await a Telegram call but abandon it after `timeout` seconds.

    wait_for() would also wait for the cancelled call to finish cleaning up,
    which is exactly what never returns when the Pyrogram session is stuck.
    """
    task = asyncio.ensure_future(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not done:
        task.cancel()
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        raise asyncio.TimeoutError(f"sem resposta do Telegram em {timeout}s")
    return task.result()

_reconnect_lock = asyncio.Lock()
_reconnect_generation = 0

async def reconnect_telegram(bot, seen_generation, worker_id):
    """Restart the Pyrogram client once, even if several workers time out together."""
    global _reconnect_generation
    async with _reconnect_lock:
        if _reconnect_generation != seen_generation:
            return
        logger.warning(f"🔌 [W{worker_id}] Reiniciando a conexão com o Telegram")
        try:
            await telegram_call(bot.restart(), 120)
            logger.info("🔌 Conexão com o Telegram reiniciada")
        except Exception as exc:
            logger.error(f"❌ Falha ao reiniciar a conexão com o Telegram: {exc!r}")
        _reconnect_generation += 1

async def upload_worker(bot, target_chat_id, mongo, worker_id):
    logger.info(f"👷 Worker #{worker_id} Pronto")

    while True:
        try: task = await asyncio.wait_for(UPLOAD_QUEUE.get(), timeout=2.0)
        except asyncio.TimeoutError: continue

        local_path = task["path"]; filename = task["filename"]; parent = task["parent"]

        # --- LOCK: Bloqueia o arquivo para o GC não apagar ---
        ACTIVE_UPLOADS.add(local_path)
        # -----------------------------------------------------

        try:
            if filename.endswith(".partial"): continue

            if not os.path.exists(local_path): continue

            real_size = os.path.getsize(local_path)
            if real_size == 0:
                try: os.remove(local_path)
                except: pass
                continue

            logger.info(f"⬆️ [W{worker_id}] Processando: {filename} ({real_size/1024/1024:.2f} MB)")

            file_doc = await mongo.files.find_one({"name": filename, "parent": parent})
            if not file_doc:
                logger.warning(f"⚠️ [W{worker_id}] Metadados não encontrados: {filename}")
                continue

            file_uuid = file_doc.get("obfuscated_id") or str(uuid.uuid4())
            parts_metadata = list(file_doc.get("parts") or [])
            parts_by_id = {part["part_id"]: part for part in parts_metadata}
            upload_failed = False
            upload_started_at = int(file_doc.get("upload_started_at") or time.time())
            completion_message_id = None
            completion_caption = None

            await mongo.files.update_one(
                {"_id": file_doc["_id"]},
                {"$set": {
                    "status": "uploading",
                    "local_path": local_path,
                    "upload_started_at": upload_started_at,
                }},
            )

            try:
                # Envia do fim para o início. Assim, cada confirmação do
                # Telegram permite truncar imediatamente a parte confirmada e
                # devolver o espaço ao disco sem criar uma segunda cópia.
                total_size = int(file_doc.get("size") or real_size)
                total_parts = math.ceil(total_size / CHUNK_SIZE)

                async with aiofiles.open(local_path, "r+b") as f:
                    while True:
                        remaining_size = os.path.getsize(local_path)
                        if remaining_size == 0:
                            break

                        part_num = (remaining_size - 1) // CHUNK_SIZE
                        chunk_start = part_num * CHUNK_SIZE

                        # Se a parte foi registrada antes de uma interrupção,
                        # falta apenas efetivar a liberação do espaço local.
                        if part_num in parts_by_id:
                            if chunk_start == 0:
                                break
                            await f.truncate(chunk_start)
                            await f.flush()
                            logger.info(
                                f"🧹 [W{worker_id}] Espaço recuperado da parte "
                                f"{part_num + 1}/{total_parts}"
                            )
                            continue

                        await f.seek(chunk_start)
                        chunk_data = await f.read(remaining_size - chunk_start)
                        if not chunk_data:
                            raise Exception(f"Não foi possível ler a parte {part_num}")

                        chunk_name = f"{file_uuid}.part_{part_num:03d}"
                        mem_file = io.BytesIO(chunk_data); mem_file.name = chunk_name
                        part_number_width = max(2, len(str(total_parts)))
                        # Number captions by upload order. The physical part ID
                        # remains unchanged so downloads are reconstructed safely.
                        send_sequence = len(parts_by_id) + 1
                        part_label = str(send_sequence).zfill(part_number_width)
                        total_label = str(total_parts).zfill(part_number_width)
                        confirmed_bytes = sum(
                            int(part.get("file_size") or 0)
                            for part in parts_by_id.values()
                        )
                        uploaded_bytes = min(total_size, confirmed_bytes + len(chunk_data))
                        uploaded_percent = (uploaded_bytes / total_size * 100) if total_size else 100
                        visible_filename = display_filename(filename)
                        visible_destination = display_destination(parent)
                        telegram_caption = (
                            f"Worker: W{worker_id}\n"
                            f"Pasta: {visible_destination}\n"
                            f"Arquivo: {visible_filename}\n"
                            f"Parte: {part_label} de {total_label}\n"
                            f"Enviado: {format_file_size(uploaded_bytes)} de "
                            f"{format_file_size(total_size)} ({uploaded_percent:.1f}%)"
                        )
                        sent_msg = None

                        for attempt in range(1, MAX_RETRIES + 1):
                            generation = _reconnect_generation
                            try:
                                mem_file.seek(0)
                                sent_msg = await telegram_call(
                                    bot.send_document(
                                        chat_id=target_chat_id,
                                        document=mem_file,
                                        file_name=chunk_name,
                                        force_document=True,
                                        caption=telegram_caption
                                    ),
                                    UPLOAD_TIMEOUT,
                                )
                                break
                            except asyncio.TimeoutError as e:
                                logger.error(f"⏱️ [W{worker_id}] Upload travado ({attempt}): {e}")
                                await reconnect_telegram(bot, generation, worker_id)
                            except FloodWait as e:
                                w = e.value + 2; logger.warning(f"⏳ [W{worker_id}] FloodWait: {w}s")
                                await asyncio.sleep(w)
                            except RPCError as e:
                                w = (2 ** attempt); logger.error(f"❌ [W{worker_id}] Erro TG ({attempt}): {e}")
                                await asyncio.sleep(w)
                            except Exception as e:
                                logger.error(f"❌ [W{worker_id}] Erro: {e}"); await asyncio.sleep(5)

                        if not sent_msg: raise Exception(f"Falha upload parte {part_num}")

                        part_metadata = {
                            "part_id": part_num, "tg_file": sent_msg.document.file_id,
                            "tg_message": sent_msg.id, "file_size": len(chunk_data),
                            "chunk_name": chunk_name
                        }
                        parts_by_id[part_num] = part_metadata
                        parts_metadata = sorted(parts_by_id.values(), key=lambda part: part["part_id"])

                        # Primeiro persiste a confirmação. Só depois remove os
                        # bytes locais, evitando perda de dados em caso de falha.
                        await mongo.files.update_one(
                            {"_id": file_doc["_id"]},
                            {"$set": {
                                "parts": parts_metadata,
                                "obfuscated_id": file_uuid,
                                "status": "uploading",
                            }}
                        )
                        # A última parte permanece até o commit final dos
                        # metadados; logo depois o arquivo inteiro é removido.
                        if chunk_start == 0:
                            completion_message_id = sent_msg.id
                            completion_caption = telegram_caption
                            del chunk_data
                            mem_file.close()
                            break
                        await f.truncate(chunk_start)
                        await f.flush()
                        del chunk_data
                        mem_file.close()
                        logger.info(
                            f"🧹 [W{worker_id}] Parte {part_num + 1}/{total_parts} "
                            "confirmada e removida do disco"
                        )
                        await asyncio.sleep(0.2)

            except Exception as e:
                logger.error(f"❌ [W{worker_id}] Abortado: {filename}: {e}"); upload_failed = True; Metrics.log_fail()

            if upload_failed:
                await mongo.files.update_one(
                    {"_id": file_doc["_id"]},
                    {"$set": {"status": "failed", "local_path": local_path}},
                )

            if not upload_failed:
                if completion_message_id is None and 0 in parts_by_id:
                    completion_message_id = parts_by_id[0].get("tg_message")
                    width = max(2, len(str(total_parts)))
                    total_label = str(total_parts).zfill(width)
                    completion_caption = (
                        f"Worker: W{worker_id}\n"
                        f"Pasta: {display_destination(parent)}\n"
                        f"Arquivo: {display_filename(filename)}\n"
                        f"Parte: {total_label} de {total_label}\n"
                        f"Enviado: {format_file_size(total_size)} de "
                        f"{format_file_size(total_size)} (100.0%)"
                    )

                upload_finished_at = int(time.time())
                await mongo.files.update_one(
                    {"_id": file_doc["_id"]},
                    {"$set": {"size": total_size, "uploaded_at": upload_finished_at, "parts": parts_metadata, "obfuscated_id": file_uuid, "status": "completed"}, "$unset": {"uploadId": 1, "local_path": 1, "upload_started_at": 1}}
                )
                if completion_message_id and completion_caption:
                    duration_minutes = max(
                        0.0,
                        (upload_finished_at - upload_started_at) / 60,
                    )
                    completed_caption = (
                        f"{completion_caption}\n\n"
                        "✅\n"
                        "UPLOAD CONCLUÍDO\n"
                        f"Hora de início: {datetime.fromtimestamp(upload_started_at):%d/%m/%Y %H:%M:%S}\n"
                        f"Hora de término: {datetime.fromtimestamp(upload_finished_at):%d/%m/%Y %H:%M:%S}\n"
                        f"Duração: {duration_minutes:.1f} minutos"
                    )
                    try:
                        await telegram_call(
                            bot.edit_message_caption(
                                chat_id=target_chat_id,
                                message_id=completion_message_id,
                                caption=completed_caption,
                            ),
                            120,
                        )
                    except Exception as exc:
                        logger.warning(
                            "⚠️ [W%s] Não foi possível confirmar a conclusão na legenda: %s",
                            worker_id,
                            exc,
                        )
                    try:
                        # Telegram renders an emoji-only message in the large
                        # style, providing a clear visual completion marker.
                        await telegram_call(
                            bot.send_message(
                                chat_id=target_chat_id,
                                text="✅",
                                reply_to_message_id=completion_message_id,
                            ),
                            120,
                        )
                    except Exception as exc:
                        logger.warning(
                            "⚠️ [W%s] Não foi possível enviar o tique de conclusão: %s",
                            worker_id,
                            exc,
                        )
                logger.info(f"✅ [W{worker_id}] Concluído: {filename}")
                Metrics.log_success(total_size)
                # Agora sim o GC ou nós mesmos podemos remover
                try: os.remove(local_path)
                except: pass
                cleanup_rclone_cache_entry(parent, filename)

        except Exception as e: logger.error(f"❌ [W{worker_id}] Crítico: {e}")
        finally:
            # --- UNLOCK: Libera o arquivo ---
            ACTIVE_UPLOADS.discard(local_path)
            UPLOAD_QUEUE.task_done()

async def resolve_channel(bot):
    raw_chat = environ.get("CHAT_ID")
    target_chat = int(raw_chat) if raw_chat and raw_chat.lstrip("-").isdigit() else raw_chat

    logger.info("🔍 Verificando acesso ao canal...")
    try:
        async for dialog in bot.get_dialogs(limit=50): pass
    except: pass

    try:
        chat = await bot.get_chat(target_chat)
        logger.info(f"✅ Canal Confirmado: {chat.title} (ID: {chat.id})")
        try: await bot.send_message(chat.id, "🔄 Nebula FTP MonoBot Conectado", disable_notification=True)
        except: pass
        return chat.id
    except Exception as e:
        logger.critical(f"❌ Canal inválido '{target_chat}': {e}"); return None

async def main():
    api_id = int(environ.get("API_ID"))
    api_hash = environ.get("API_HASH")
    token_str = environ.get("BOT_TOKENS") or environ.get("BOT_TOKEN")
    token = token_str.split(",")[0].strip()

    if not token: logger.critical("❌ Sem token!"); return

    bot = Client("Nebula_MonoBot", api_id=api_id, api_hash=api_hash, bot_token=token)
    logger.info("🤖 Iniciando Bot...")
    try: await bot.start()
    except Exception as e: logger.critical(f"❌ Falha ao iniciar bot: {e}"); return

    target_chat_id = await resolve_channel(bot)
    if not target_chat_id: await bot.stop(); return

    loop = asyncio.get_event_loop()
    try:
        mongo = AsyncIOMotorClient(environ.get("MONGODB"), io_loop=loop, w="majority").ftp
        await setup_database_indexes(mongo)
    except Exception as e: logger.critical(f"❌ Erro DB: {e}"); return

    MongoDBPathIO.db = mongo; MongoDBPathIO.tg = bot
    server = Server(MongoDBUserManager(mongo), MongoDBPathIO)
    enable_utf8_ftp_commands(server)
    await register_bot_commands(bot, mongo)
    await restore_pending_uploads(mongo)
    await reconcile_rclone_cache(mongo)

    asyncio.create_task(garbage_collector())
    asyncio.create_task(stats_reporter())
    asyncio.create_task(folder_watcher(mongo))
    asyncio.create_task(disk_space_monitor())

    for i in range(MAX_WORKERS): asyncio.create_task(upload_worker(bot, target_chat_id, mongo, i+1))

    port = int(environ.get("PORT", 2121))
    logger.info(f"🚀 Nebula FTP (MonoBot) Rodando na porta {port}")

    ftp_server_task = asyncio.create_task(server.run(environ.get("HOST", "0.0.0.0"), port))

    stop_event = asyncio.Event()
    loop.add_signal_handler(signal.SIGINT, stop_event.set)
    loop.add_signal_handler(signal.SIGTERM, stop_event.set)

    try: await stop_event.wait()
    except asyncio.CancelledError: pass
    finally:
        logger.info("⏳ Shutdown...")
        try:
            if not UPLOAD_QUEUE.empty(): await asyncio.wait_for(UPLOAD_QUEUE.join(), timeout=30)
        except: pass
        await server.close(); await bot.stop(); logger.info("👋 Desligado.")

if __name__ == "__main__":
    try: asyncio.run(main())
    except (KeyboardInterrupt, SystemExit): pass

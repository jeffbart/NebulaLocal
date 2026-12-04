from locale import LC_ALL, setlocale as _setlocale
from threading import Lock
from contextlib import contextmanager
from asyncio import Event, IncompleteReadError, Queue

# ADICIONADO: Fila Global de Upload
UPLOAD_QUEUE = Queue()
DISK_SPACE_AVAILABLE = Event()
DISK_SPACE_AVAILABLE.set()

# Caminhos staging\<uuid>_<nome> de recebimentos FTP (PUT) em andamento. O
# Garbage Collector consulta isto para nunca apagar um arquivo que ainda
# esta sendo escrito, por mais lento/antigo que o recebimento seja.
ACTIVE_RECEIVES = set()

__all__ = (
    "StreamIO",
    "wrap_with_container",
    "AbstractAsyncLister",
    "setlocale",
    "UPLOAD_QUEUE", # Exportar a fila
    "DISK_SPACE_AVAILABLE",
    "ACTIVE_RECEIVES",
)

class AsyncStreamIterator:
    def __init__(self, read_coro):
        self.read_coro = read_coro

    def __aiter__(self):
        return self

    async def __anext__(self):
        # All FTP data streams stop consuming network bytes while the staging
        # disk is below its configured reserve.
        await DISK_SPACE_AVAILABLE.wait()
        data = await self.read_coro()
        if data:
            return data
        else:
            raise StopAsyncIteration

class AbstractAsyncLister:
    async def _to_list(self):
        items = []
        async for item in self:
            items.append(item)
        return items

    def __aiter__(self):
        return self

    def __await__(self):
        return self._to_list().__await__()

def wrap_with_container(o):
    if isinstance(o, str):
        o = (o,)
    return o

class StreamIO:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer

    async def readline(self):
        return await self.reader.readline()

    async def read(self, count=-1):
        return await self.reader.read(count)

    async def readexactly(self, count):
        try:
            return await self.reader.readexactly(count)
        except IncompleteReadError as e:
            return e.partial

    async def write(self, data):
        self.writer.write(data)
        await self.writer.drain()

    def close(self):
        self.writer.close()

    async def __aenter__(self):
        pass

    async def __aexit__(self, *args, **kwargs):
        self.close()

    def iter_by_block(self, count=8192):
        return AsyncStreamIterator(lambda: self.readexactly(count))

LOCALE_LOCK = Lock()

@contextmanager
def setlocale(name):
    with LOCALE_LOCK:
        old_locale = _setlocale(LC_ALL)
        try:
            yield _setlocale(LC_ALL, name)
        finally:
            _setlocale(LC_ALL, old_locale)

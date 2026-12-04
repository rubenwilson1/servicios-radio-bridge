from collections import deque

class AudioChunkBuffer:
    """Chunk queue with constant-time frame accounting; caller owns locking."""
    def __init__(self):
        self._chunks = deque()
        self.frames = 0

    def __bool__(self):
        return bool(self._chunks)

    def __len__(self):
        return len(self._chunks)

    def __iter__(self):
        return iter(self._chunks)

    def __getitem__(self, index):
        return self._chunks[index]

    def __setitem__(self, index, chunk):
        old = self._chunks[index]
        self._chunks[index] = chunk
        self.frames += len(chunk) - len(old)

    def append(self, chunk):
        self._chunks.append(chunk)
        self.frames += len(chunk)

    def popleft(self):
        chunk = self._chunks.popleft()
        self.frames -= len(chunk)
        return chunk

"""A fake embedding endpoint for tests: deterministic vectors, injectable failure."""

from cartiq.embeddings import DIMENSIONS, EmbeddingError


class FakeEmbeddings:
    """Embeds each text as a unit vector on an axis chosen from its length.

    Set ``error`` to make the next calls raise it; every batch is recorded.
    """

    def __init__(self, error: Exception | None = None):
        self.error = error
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.error is not None:
            raise self.error
        vectors = []
        for text in texts:
            vector = [0.0] * DIMENSIONS
            vector[len(text) % DIMENSIONS] = 1.0
            vectors.append(vector)
        return vectors


def outage() -> EmbeddingError:
    return EmbeddingError("embedding endpoint unavailable")

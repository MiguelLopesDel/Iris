"""The search backend's contract: what the web API needs from a library.

The routes depend only on this; ``core.search.backend.create_backend`` returns the
implementation (``LocalBackend``). Other modules appear only in annotations, so
this module imports none of them when it runs (docs/architecture.md).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PIL import Image

    from core.features.duplicates import DuplicateGroup
    from core.search.search_types import IndexRecord, SearchOptions, SearchResult


class SearchBackend(ABC):
    """Abstract interface for the Iris search backend."""
    
    @property
    @abstractmethod
    def has_audio_support(self) -> bool: pass
    
    @property
    @abstractmethod
    def weights(self) -> dict[str, float]: pass
    
    @abstractmethod
    def get_record(self, idx: int) -> IndexRecord | None: pass

    def prefetch_records(self, indices: Sequence[int], *, text: bool = True) -> None:  # noqa: B027 - optional
        """These records are about to be asked for: read what they need from disk together.

        ``text=False``: they are shown without their text (a grid), so it need not be read.
        """

    @abstractmethod
    def get_all_records(self) -> Sequence[IndexRecord]: pass

    @abstractmethod
    def get_total_records(self) -> int: pass

    @abstractmethod
    def get_record_metadata_json(self, db_id: int) -> str: pass

    @abstractmethod
    def replace_record_metadata_json(self, db_id: int, expected: str, metadata_json: str) -> bool: pass

    # --- Search ---
    @abstractmethod
    def search_text(self, query: str, options: SearchOptions) -> list[SearchResult]: pass

    def search_words(self, query: str, options: SearchOptions, fields: str = "all") -> list[SearchResult]:
        """Items whose text holds the query's words; needs no model. ``fields``: all or written."""
        raise NotImplementedError

    def search_phrases(self, query: str, vector: Any, options: SearchOptions, floor: float) -> list[SearchResult]:
        """Items whose annotation means about the same as the query, given its vector (core/phrase_encoder)."""
        raise NotImplementedError

    @abstractmethod
    def search_image(self, image: Image.Image, options: SearchOptions) -> list[SearchResult]: pass

    @abstractmethod
    def search_similar(self, idx: int, options: SearchOptions) -> list[SearchResult]: pass
    
    @abstractmethod
    def search_audio_text(self, query: str, top_k: int) -> list[SearchResult]: pass

    @abstractmethod
    def random_results(self, n: int, *, light: bool = False) -> list[SearchResult]: pass

    # --- Duplicates ---
    @abstractmethod
    def find_duplicate_groups(self, threshold: float, max_neighbors: int) -> list[DuplicateGroup]: pass

    # --- Collections ---
    @abstractmethod
    def list_collections(self) -> list[dict]: pass

    @abstractmethod
    def create_collection(self, name: str) -> int: pass

    @abstractmethod
    def rename_collection(self, collection_id: int, new_name: str) -> bool: pass

    @abstractmethod
    def set_collection_cover(self, collection_id: int, db_id: int | None) -> bool: pass

    @abstractmethod
    def delete_collection(self, collection_id: int) -> bool: pass

    @abstractmethod
    def get_record_collections(self, db_id: int) -> list[dict]: pass

    @abstractmethod
    def add_records_to_collection(self, db_ids: list[int], collection_id: int) -> int: pass

    @abstractmethod
    def remove_records_from_collection(self, db_ids: list[int], collection_id: int) -> int: pass

    @abstractmethod
    def get_collection_members(self, collection_id: int) -> list[int]: pass

    @abstractmethod
    def get_collection_db_ids(self, collection_ids: frozenset[int]) -> frozenset[int]: pass

    # --- Concepts ---
    @abstractmethod
    def has_concept_tables(self) -> bool: pass

    @abstractmethod
    def list_concepts(self) -> list[dict]: pass

    @abstractmethod
    def create_concept(self, name: str, category: str, description: str, search_terms: str, auto_threshold: float = 0.65) -> int: pass

    @abstractmethod
    def update_concept(self, concept_id: int, **kwargs) -> None: pass

    @abstractmethod
    def delete_concept(self, concept_id: int) -> None: pass

    @abstractmethod
    def get_confirmed_meme_ids(self, concept_id: int) -> set[int]: pass

    @abstractmethod
    def get_references(self, concept_id: int) -> list[dict]: pass

    @abstractmethod
    def add_reference(self, concept_id: int, emb_bytes: bytes, thumb_bytes: bytes, file_path: str) -> None: pass

    @abstractmethod
    def delete_reference(self, reference_id: int) -> None: pass

    @abstractmethod
    def set_media_confirmed(self, concept_id: int, db_ids: list[int]) -> None: pass

    @abstractmethod
    def set_media_rejected(self, concept_id: int, db_ids: list[int]) -> None: pass

    @abstractmethod
    def get_media_concepts(self, db_id: int) -> list[dict]: pass

    @abstractmethod
    def get_concept_db_ids(self, concept_ids: frozenset[int]) -> frozenset[int]: pass

    @abstractmethod
    def find_concept_matches(self, concept_id: int, top_k: int = 80, min_score: float = 0.65) -> list[tuple[int, float]]: pass

    @abstractmethod
    def encode_image(self, img: Image.Image) -> Any: pass

    # --- Faces / Persons ---
    @abstractmethod
    def has_face_tables(self) -> bool: pass

    @abstractmethod
    def search_face(
        self, image: Image.Image, top_k: int = 50, *, light: bool = False
    ) -> list[SearchResult] | None: pass

    @abstractmethod
    def search_face_by_record(
        self, idx: int, top_k: int = 50, *, light: bool = False
    ) -> list[SearchResult] | None: pass

    @abstractmethod
    def search_face_by_face(self, face_id: int, top_k: int = 50, *, light: bool = False) -> list[SearchResult]: pass

    @abstractmethod
    def list_persons(self, include_single: bool = True, *, named_only: bool = False) -> list[dict]: pass

    def person_name(self, person_id: int) -> str | None:
        """A person's name ("" unnamed), None when there is no such person."""
        person = next((p for p in self.list_persons() if p["id"] == person_id), None)
        return None if person is None else (person.get("name") or "")

    @abstractmethod
    def get_person_media(self, person_id: int, *, light: bool = False) -> list[SearchResult]: pass

    @abstractmethod
    def rename_person(self, person_id: int, name: str) -> None: pass

    @abstractmethod
    def merge_persons(self, source_id: int, target_id: int) -> None: pass

    @abstractmethod
    def delete_person(self, person_id: int) -> None: pass

    @abstractmethod
    def cluster_faces(self, recluster: bool = False) -> dict: pass

    @abstractmethod
    def get_media_faces(self, meme_id: int) -> list[dict]: pass

    @abstractmethod
    def create_person(self, name: str) -> int: pass

    @abstractmethod
    def set_face_person(self, face_id: int, person_id: int | None) -> None: pass

    def add_person_media(self, person_id: int, meme_ids: list[int]) -> int:
        raise NotImplementedError

    def remove_person_media(self, person_id: int, meme_ids: list[int]) -> int:
        raise NotImplementedError

    def index_of_db_id(self, db_id: int) -> int | None:
        return None

    @abstractmethod
    def get_media_persons(self, meme_ids: list[int]) -> dict[int, list[dict]]: pass

    @abstractmethod
    def get_face_thumbnail(self, face_id: int) -> bytes | None: pass

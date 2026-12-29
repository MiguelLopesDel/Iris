"""Modelos de resposta das rotas de leitura da API.

Existem por um bug concreto: o cliente Android declarava ``name`` como string
não-nulável, o servidor devolve ``null`` para pessoa sem nome, e a aba Pessoas
quebrava inteira — sem que nada no servidor documentasse que aquele campo é
nulável. Com os modelos declarados, o FastAPI publica um ``/openapi.json``
preciso e essa divergência passa a ser detectável (e, no limite, os modelos do
cliente passam a ser geráveis a partir do schema) em vez de virar bug de campo.

**Por que ``extra="allow"`` em tudo**: o FastAPI filtra a resposta pelo modelo
declarado. Um campo que exista no retorno mas falte no modelo é descartado em
silêncio — sem erro, sem log — e só aparece como tela quebrada na UI web. Com
``extra="allow"`` o schema documenta os campos conhecidos sem nunca engolir um
campo esquecido. É deliberadamente a opção conservadora: documenta sem poder
causar regressão.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class _Out(BaseModel):
    """Base de toda resposta: nunca descarta campo não declarado."""

    model_config = ConfigDict(extra="allow")


# ── Blocos reutilizados ──────────────────────────────────────────────────────


class MediaPersonRefOut(_Out):
    id: int
    name: str | None = None
    face_id: int | None = None
    # Marked on this media by hand, where no face of theirs was detected.
    marked: bool = False


class MediaConceptRefOut(_Out):
    id: int
    name: str | None = None
    category: str = ""
    confirmed: bool = False


class CollectionRefOut(_Out):
    id: int
    name: str | None = None


# The ``light`` opt-in of the list endpoints (records, album members, searches,
# a person's media): only what a grid shows. Off by default, so clients that read
# the text from a list (installed apps) keep getting it.
SUBJECT_HELP = "One of an item's tags (its subjects): only items tagged with it"
ALBUM_HELP = "A smart album (camera, videos, favorites...): only its items"
LIGHT_HELP = (
    "Only what a grid shows: the text fields and the path come back null, persons"
    " empty and the score details without text; the items' text is not read and their files are not looked for. Both"
    " come with GET /api/records/{index}."
)


class RecordOut(_Out):
    index: int
    db_id: int | None = None
    arquivo: str = ""
    resolved_path: str | None = None
    texto_extraido: str | None = None
    descricao_ia: str | None = None
    tags: str | None = None
    visual_json: str | None = None
    objects: str | None = None
    style: str | None = None
    source_work: str | None = None
    humor: str | None = None
    context: str | None = None
    content_hash: str | None = None
    file_size: int | None = None
    file_mtime: float | None = None
    media_type: str = "image"
    thumbnail_url: str = ""
    thumb_hash: str = ""
    # Marcada com coração por quem é dona da biblioteca.
    favorite: bool = False
    persons: list[MediaPersonRefOut] = []


class RecordDetailOut(RecordOut):
    caminho: str | None = None
    score_details: dict[str, Any] = {}
    collections: list[CollectionRefOut] = []
    concepts: list[MediaConceptRefOut] = []


class SearchResultOut(RecordOut):
    score: float | None = None
    score_details: dict[str, Any] = {}


# ── Respostas de rota ────────────────────────────────────────────────────────


class HealthOut(_Out):
    status: str
    mode: str
    protocol: int = 0
    min_protocol: int = 0


class CapabilitiesOut(_Out):
    semantic_search: bool = False
    # This library's annotations can be searched by meaning (core/phrase_index).
    annotation_synonyms: bool = False
    image_search: bool = False
    # Finding items similar to one already in the library only needs stored vectors, not a live model.
    similar_search: bool = False
    face_search: bool = False
    host_administration: bool = False
    folder_import: bool = False
    host_backup: bool = False
    open_host_folder: bool = False
    webchat_enrichment: bool = False


class CurrentUserOut(_Out):
    username: str = ""
    display_name: str = ""
    is_admin: bool = False


class ServerInfoOut(_Out):
    total_records: int = 0
    db_path: str = ""
    media_root: str = ""
    model_name: str = ""
    load_model: bool = False
    multiuser: bool = False
    # Objeto quando há sessão, ausente fora do modo multiusuário. Inferir isso
    # de uma fixture single-user daria `str` e quebraria só com login ativo —
    # foi o que o teste de isolamento entre bibliotecas pegou.
    current_user: CurrentUserOut | None = None
    has_concepts: bool = False
    has_faces: bool = False
    missing_count: int | None = None
    extension_counts: dict[str, int] = {}
    # Quanto do acervo cada detector consegue enxergar. Separado de
    # total_records de propósito: qualidade do detector e cobertura de
    # metadado são coisas diferentes, e só uma delas era reportada.
    fingerprint_coverage: dict[str, Any] = {}
    databases: list[str] = []
    capabilities: CapabilitiesOut | None = None


class TimelineBucketOut(_Out):
    """Um mês do acervo, e onde ele começa na listagem ordenada por data."""

    month: str
    count: int
    # Posição do primeiro item do mês na mesma ordenação que /api/records
    # devolve com sort_by=data. É isto que deixa um scrubber saltar direto
    # para "junho de 2024" sem ter baixado o que vem antes.
    offset: int


class TimelineDayOut(_Out):
    """Um dia do acervo, e onde ele começa na listagem ordenada por data."""

    day: str
    count: int
    offset: int


class TimelineOut(_Out):
    total: int = 0
    buckets: list[TimelineBucketOut] = []
    # Presente apenas quando granularity=day é pedido; omitido no modo padrão
    # para manter a resposta compacta e compatível com clientes anteriores.
    days: list[TimelineDayOut] | None = None


class DocumentKindOut(_Out):
    key: str
    title: str
    count: int
    # A capa: a mais recente desse tipo.
    cover: RecordOut | None = None


class DocumentKindsOut(_Out):
    total: int
    kinds: list[DocumentKindOut] = []


class LibraryVersionOut(_Out):
    """Muda sempre que entra ou sai uma mídia; a galeria compara e só então recarrega."""

    version: str
    total: int


class OnThisDayYearOut(_Out):
    """As mídias de um ano anterior tiradas neste mesmo dia."""

    year: int
    years_ago: int
    # Quantas há naquele dia; ``records`` traz no máximo ``per_year`` delas.
    total: int
    records: list[RecordOut] = []
    # As que representam o dia no cartão: da câmera antes de capturas de tela.
    covers: list[RecordOut] = []


class OnThisDayOut(_Out):
    date: str
    years: list[OnThisDayYearOut] = []


class RecordsPageOut(_Out):
    page: int
    per_page: int
    total: int
    total_pages: int
    # Of this page; null for a light page, which looks for no file.
    missing_count: int | None = 0
    records: list[RecordOut] = []
    # The whole library by kind ({"image": n, "video": n, "audio": n}), not
    # just this filter: the gallery header says what the library holds.
    type_counts: dict[str, int] = {}
    # The subject the list was narrowed to; missing where the server does not know the filter.
    subject: str = ""


class SearchResponseOut(_Out):
    query: str = ""
    total: int = 0
    results: list[SearchResultOut] = []
    # The query reached an English-only model untranslated.
    untranslated: bool = False


class SourceSearchResponseOut(SearchResponseOut):
    """Busca a partir de uma mídia/rosto já no catálogo, não de texto."""

    source_index: int | None = None
    source_face: int | None = None
    filename: str | None = None


class PersonOut(_Out):
    id: int
    # Nulável de propósito: é exatamente o campo que quebrava o cliente.
    name: str | None = None
    cover_face_id: int | None = None
    media_count: int = 0
    face_count: int = 0
    # A person marked only by hand has no face: one of their media shows instead.
    cover_thumbnail_url: str = ""


class PersonsOut(_Out):
    persons: list[PersonOut] = []
    # People seen in a single photo and not named, left out unless asked for.
    hidden_single: int = 0
    # The account turned face grouping off (Privacy and AI): nothing is grouped.
    faces_enabled: bool = True


class PersonMediaOut(_Out):
    person_id: int
    person_name: str = ""
    total: int = 0
    results: list[SearchResultOut] = []


class FaceOut(_Out):
    id: int
    person_id: int | None = None
    bbox: str = ""
    det_score: float = 0.0
    frame_time: float | None = None
    # Put on its person by hand: grouping never moves it.
    confirmed: bool = False


class RecordFacesOut(_Out):
    faces: list[FaceOut] = []


class CollectionOut(_Out):
    id: int
    name: str | None = None
    description: str = ""
    count: int = 0
    # The chosen cover's thumbnail, or else the most recently added item's;
    # empty for an empty album.
    cover_url: str = ""
    # True when a person chose the cover ("Usar como capa").
    cover_chosen: bool = False


class SmartAlbumOut(_Out):
    # all, camera, screenshots, videos, audio, whatsapp, favorites, downloads, gifs
    key: str
    count: int = 0
    # Thumbnail of the newest item; empty for an empty album.
    cover_url: str = ""


class YearFacetOut(_Out):
    year: int
    count: int = 0


class LocationFacetOut(_Out):
    label: str
    count: int = 0


class SourceFacetOut(_Out):
    # camera, screenshots, whatsapp, downloads
    key: str
    count: int = 0


class SearchFacetsOut(_Out):
    years: list[YearFacetOut] = []
    locations: list[LocationFacetOut] = []
    sources: list[SourceFacetOut] = []


class SmartAlbumsOut(_Out):
    albums: list[SmartAlbumOut] = []


class CollectionsOut(_Out):
    collections: list[CollectionOut] = []


class CollectionMembersOut(_Out):
    db_ids: list[int] = []
    records: list[RecordOut] = []


class ConceptOut(_Out):
    id: int
    name: str | None = None
    description: str | None = None
    reference_count: int = 0
    match_count: int = 0


class ConceptsOut(_Out):
    concepts: list[ConceptOut] = []


class RecordMetadataOut(_Out):
    # Conteúdo aberto: depende do que EXIF/ffprobe encontrou no arquivo.
    curated: dict[str, Any] = {}
    full: dict[str, Any] = {}
    path_exists: bool = False


class ImportStatusOut(_Out):
    id: str | None = None
    status: str = "idle"
    done: int = 0
    total: int = 0
    imported: int = 0
    quarantined: int = 0
    current: str = ""
    message: str = ""
    started_at: str | None = None
    finished_at: str | None = None


class ImportReviewOut(_Out):
    categories: list[Any] = []
    total: int = 0
    items: list[Any] = []


class ImportSuggestionsOut(_Out):
    job_id: str = ""
    suggestions: list[Any] = []


class BackupConfigOut(_Out):
    backup_dir: str = ""
    backup_auto: bool = True
    backup_keep_last: int = 10
    media_originals_root: str = ""
    dir_ok: bool = False
    warnings: list[Any] = []
    error: str = ""


class FilesystemOut(_Out):
    path: str
    parent: str
    directories: list[Any] = []


class ImportStartedOut(_Out):
    ok: bool
    job_id: str


class CollectionFromSuggestionOut(_Out):
    collection_id: int | None = None
    name: str = ""
    added: int = 0


class CollectionMembersAddedOut(_Out):
    added: int = 0


class BackupSnapshotsOut(_Out):
    configured: bool = False
    # Ausente quando não há destino configurado — sem default para o FastAPI
    # não inventar um diretório vazio numa resposta que não o continha.
    backup_dir: str | None = None
    snapshots: list[Any] = []


class UploadSearchResponseOut(SearchResponseOut):
    """Busca a partir de arquivo enviado: identificada pelo nome do upload."""

    filename: str | None = None
    groups: list[list[SearchResultOut]] | None = None


class ConceptMatchesOut(_Out):
    matches: list[SearchResultOut] = []


class ConceptReferencesOut(_Out):
    references: list[Any] = []


class ConceptAssociationsOut(_Out):
    page: int
    per_page: int
    total: int
    total_pages: int
    records: list[RecordOut] = []


class ConceptCreatedOut(_Out):
    id: int


class ConceptWithReferencesOut(_Out):
    id: int
    references: int = 0


class EnrichmentJobStartedOut(_Out):
    job_id: str
    total: int = 0
    cached: int = 0
    force: bool = False
    research: bool = False


class EnrichmentSuggestionsOut(_Out):
    suggestions: list[Any] = []


class DuplicatesOut(_Out):
    threshold: float
    max_neighbors: int
    min_group_size: int
    total_groups: int
    groups: list[Any] = []
    # Pairs an embedding considers close, kept apart from `groups` on purpose:
    # they are a resemblance, not a claim that two files are the same picture.
    total_similar_pairs: int = 0
    similar_pairs: list[Any] = []


class TrashOut(_Out):
    moved: int = 0
    failed: int = 0


class OkOut(_Out):
    """Retorno das rotas de mutação: ``ok`` mais o que a operação reportar.

    ``ok`` é obrigatório de propósito. Com um default, uma rota que tivesse um
    caminho retornando dict sem ``ok`` ganharia ``"ok": true`` injetado em
    silêncio — afirmando sucesso onde o código não afirmou nada. Sem default, o
    FastAPI levanta ResponseValidationError e o teste acusa.
    """

    ok: bool

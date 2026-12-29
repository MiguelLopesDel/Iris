package com.iris.app.data.repository

import com.iris.app.data.model.IrisCollection
import com.iris.app.data.model.Person
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.SearchFacets
import com.iris.app.data.model.SearchResponse
import com.iris.app.data.model.ServerInfo
import kotlinx.coroutines.flow.StateFlow

/**
 * Narrow data boundary for [com.iris.app.ui.screens.search.SearchViewModel]
 * so search routing, capability fallback, and close-in-meaning enrichment stay
 * testable on the JVM without Android framework dependencies.
 */
interface SearchDataSource {
    val sessionIdentity: StateFlow<String?>

    suspend fun getServerInfo(): Result<ServerInfo>
    suspend fun getSearchFacets(): Result<SearchFacets>
    suspend fun getPersons(): Result<List<Person>>
    /** The user's own albums, offered by the filter panel. */
    suspend fun getCollections(): Result<List<IrisCollection>> = Result.success(emptyList())
    suspend fun getRecords(
        page: Int,
        perPage: Int,
        sortBy: String,
        mediaType: String,
        filters: Map<String, String>,
    ): Result<RecordsResponse>

    suspend fun searchWords(
        query: String,
        fields: String = "all",
        topK: Int = 50,
        mediaType: String = "all",
        filters: Map<String, String> = emptyMap(),
    ): Result<SearchResponse>

    suspend fun searchMeaning(
        query: String,
        strict: Boolean = true,
        topK: Int = 50,
        mediaType: String = "all",
        filters: Map<String, String> = emptyMap(),
    ): Result<SearchResponse>

    suspend fun searchText(
        query: String,
        topK: Int = 50,
        threshold: Float = 0.15f,
        balance: Float = 0.5f,
        textBonus: Float = 1.0f,
        lexicalWeight: Float = 0.25f,
        translate: Boolean = true,
        mediaType: String = "all",
        filters: Map<String, String> = emptyMap(),
    ): Result<SearchResponse>

    suspend fun searchFilename(
        query: String,
        topK: Int = 50,
        mediaType: String = "all",
        filters: Map<String, String> = emptyMap(),
    ): Result<SearchResponse>

    suspend fun searchImage(
        imageBytes: ByteArray,
        filename: String,
        mimeType: String,
        topK: Int = 50,
        threshold: Float = 0.15f,
        balance: Float = 0.5f,
        textBonus: Float = 1.0f,
        lexicalWeight: Float = 0.25f,
        mediaType: String = "all",
    ): Result<SearchResponse>

    suspend fun searchFace(
        imageBytes: ByteArray,
        filename: String,
        mimeType: String,
        topK: Int = 50,
    ): Result<SearchResponse>

    suspend fun searchRandom(count: Int = 30): Result<SearchResponse>

    /** A search is about to be typed: the server may load what it needs. Never fails. */
    suspend fun warmSearch() {}
}

class RepositorySearchDataSource(
    private val repository: IrisRepository,
) : SearchDataSource {
    override val sessionIdentity: StateFlow<String?>
        get() = repository.credentialsStore.sessionIdentity

    override suspend fun getServerInfo(): Result<ServerInfo> = repository.getServerInfo()

    override suspend fun getSearchFacets(): Result<SearchFacets> = repository.getSearchFacets()

    override suspend fun getPersons(): Result<List<Person>> = repository.getPersons()

    override suspend fun getCollections(): Result<List<IrisCollection>> = repository.getCollections()

    override suspend fun getRecords(
        page: Int,
        perPage: Int,
        sortBy: String,
        mediaType: String,
        filters: Map<String, String>,
    ): Result<RecordsResponse> = repository.getRecords(
        page = page,
        perPage = perPage,
        sortBy = sortBy,
        mediaType = mediaType,
        filters = filters,
    )

    override suspend fun searchWords(
        query: String,
        fields: String,
        topK: Int,
        mediaType: String,
        filters: Map<String, String>,
    ): Result<SearchResponse> = repository.searchWords(
        query = query,
        fields = fields,
        topK = topK,
        mediaType = mediaType,
        filters = filters,
    )

    override suspend fun searchMeaning(
        query: String,
        strict: Boolean,
        topK: Int,
        mediaType: String,
        filters: Map<String, String>,
    ): Result<SearchResponse> = repository.searchMeaning(
        query = query,
        strict = strict,
        topK = topK,
        mediaType = mediaType,
        filters = filters,
    )

    override suspend fun searchText(
        query: String,
        topK: Int,
        threshold: Float,
        balance: Float,
        textBonus: Float,
        lexicalWeight: Float,
        translate: Boolean,
        mediaType: String,
        filters: Map<String, String>,
    ): Result<SearchResponse> = repository.searchText(
        query = query,
        topK = topK,
        threshold = threshold,
        balance = balance,
        textBonus = textBonus,
        lexicalWeight = lexicalWeight,
        translate = translate,
        mediaType = mediaType,
        filters = filters,
    )

    override suspend fun searchFilename(
        query: String,
        topK: Int,
        mediaType: String,
        filters: Map<String, String>,
    ): Result<SearchResponse> = repository.searchFilename(
        query = query,
        topK = topK,
        mediaType = mediaType,
        filters = filters,
    )

    override suspend fun searchImage(
        imageBytes: ByteArray,
        filename: String,
        mimeType: String,
        topK: Int,
        threshold: Float,
        balance: Float,
        textBonus: Float,
        lexicalWeight: Float,
        mediaType: String,
    ): Result<SearchResponse> = repository.searchImage(
        imageBytes = imageBytes,
        filename = filename,
        mimeType = mimeType,
        topK = topK,
        threshold = threshold,
        balance = balance,
        textBonus = textBonus,
        lexicalWeight = lexicalWeight,
        mediaType = mediaType,
    )

    override suspend fun searchFace(
        imageBytes: ByteArray,
        filename: String,
        mimeType: String,
        topK: Int,
    ): Result<SearchResponse> = repository.searchFace(
        imageBytes = imageBytes,
        filename = filename,
        mimeType = mimeType,
        topK = topK,
    )

    override suspend fun searchRandom(count: Int): Result<SearchResponse> =
        repository.searchRandom(count = count)

    override suspend fun warmSearch() = repository.warmSearch()
}

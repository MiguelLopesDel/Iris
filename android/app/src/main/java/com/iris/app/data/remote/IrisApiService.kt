package com.iris.app.data.remote

import com.iris.app.data.model.ChangesResponse
import com.iris.app.data.model.IngestLimits
import com.iris.app.data.model.IngestResponse
import com.iris.app.data.model.CollectionMembersResponse
import com.iris.app.data.model.CollectionsResponse
import com.iris.app.data.model.ConceptsResponse
import com.iris.app.data.model.DeviceLoginResponse
import com.iris.app.data.model.DeviceRefreshResponse
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.PersonMediaResponse
import com.iris.app.data.model.PersonsResponse
import com.iris.app.data.model.RecordMetadataResponse
import com.iris.app.data.model.RecordsResponse
import com.iris.app.data.model.SearchResponse
import com.iris.app.data.model.ServerInfo
import com.iris.app.data.model.SpeedTestResponse
import com.iris.app.data.model.UploadChunkResponse
import com.iris.app.data.model.UploadCompleteBatchRequest
import com.iris.app.data.model.UploadCompleteBatchResponse
import com.iris.app.data.model.UploadCompleteResponse
import com.iris.app.data.model.UploadInitRequest
import com.iris.app.data.model.UploadInitResponse
import com.iris.app.data.model.UploadInitBatchRequest
import com.iris.app.data.model.UploadInitBatchResponse
import com.iris.app.data.model.UploadStatusResponse
import com.iris.app.data.model.AddSpaceItemRequest
import com.iris.app.data.model.AddSpaceItemResponse
import com.iris.app.data.model.CreateSpaceRequest
import com.iris.app.data.model.SaveSpaceItemResponse
import com.iris.app.data.model.SpaceAlbumsResponse
import com.iris.app.data.model.SpaceItemsResponse
import com.iris.app.data.model.SpaceSearchResponse
import com.iris.app.data.model.SpaceMembersResponse
import com.iris.app.data.model.SpaceResponse
import com.iris.app.data.model.SpacesResponse
import okhttp3.MultipartBody
import okhttp3.RequestBody
import retrofit2.Response
import retrofit2.http.Body
import retrofit2.http.DELETE
import retrofit2.http.Field
import retrofit2.http.FormUrlEncoded
import retrofit2.http.GET
import retrofit2.http.Header
import retrofit2.http.Multipart
import retrofit2.http.POST
import retrofit2.http.PUT
import retrofit2.http.Part
import retrofit2.http.Path
import retrofit2.http.Query
import retrofit2.http.QueryMap

interface IrisApiService {

    // ── Device Authentication ───────────────────────────────────────────────
    @FormUrlEncoded
    @POST("api/auth/devices/login")
    suspend fun deviceLogin(
        @Field("username") username: String,
        @Field("password") password: String,
        @Field("device_name") deviceName: String,
        @Field("platform") platform: String = "android"
    ): DeviceLoginResponse

    @FormUrlEncoded
    @POST("api/auth/devices/refresh")
    suspend fun deviceRefresh(
        @Field("device_id") deviceId: String,
        @Field("refresh_token") refreshToken: String
    ): DeviceRefreshResponse

    // ── Sync Upload Protocol (Resumable & Chunked) ──────────────────────────
    @POST("api/sync/uploads")
    suspend fun initUpload(
        @Body request: UploadInitRequest
    ): UploadInitResponse

    @POST("api/sync/uploads/batch")
    suspend fun initUploadBatch(
        @Body request: UploadInitBatchRequest
    ): UploadInitBatchResponse

    @GET("api/sync/uploads/{upload_id}")
    suspend fun getUploadStatus(
        @Path("upload_id") uploadId: String
    ): UploadStatusResponse

    /** Sends synthetic bytes the server never keeps; [mode] is "discard" or "disk". */
    @POST("api/sync/speedtest")
    suspend fun speedTest(
        @Query("mode") mode: String,
        @Body body: RequestBody
    ): SpeedTestResponse

    @PUT("api/sync/uploads/{upload_id}")
    suspend fun uploadChunk(
        @Path("upload_id") uploadId: String,
        @Query("offset") offset: Long,
        @Body body: RequestBody
    ): Response<UploadChunkResponse>

    @POST("api/sync/uploads/{upload_id}/complete")
    suspend fun completeUpload(
        @Path("upload_id") uploadId: String
    ): UploadCompleteResponse

    @POST("api/sync/uploads/complete-batch")
    suspend fun completeUploadBatch(
        @Body request: UploadCompleteBatchRequest
    ): UploadCompleteBatchResponse

    /** What a batch may hold now; 404 from a server without batch ingest. */
    @GET("api/sync/ingest/limits")
    suspend fun getIngestLimits(): Response<IngestLimits>

    /**
     * Sends reserved uploads whole, back to back, and finishes them; [manifest]
     * lists them in body order as `upload_id:size`, separated by commas.
     */
    @POST("api/sync/ingest")
    suspend fun ingest(
        @Header("X-Iris-Ingest") manifest: String,
        @Body body: RequestBody
    ): Response<IngestResponse>

    // ── Change Feed Sync ────────────────────────────────────────────────────
    @GET("api/sync/changes")
    suspend fun getChanges(
        @Query("cursor") cursor: Long = 0L,
        @Query("limit") limit: Int = 200
    ): ChangesResponse

    // ── General System & Media Endpoints ────────────────────────────────────
    @GET("healthz")
    suspend fun getHealth(): com.iris.app.data.model.HealthResponse

    @GET("api/info")
    suspend fun getInfo(): ServerInfo

    @GET("api/records")
    suspend fun getRecords(
        @Query("page") page: Int = 1,
        @Query("per_page") perPage: Int = 24,
        @Query("sort_by") sortBy: String = "importacao",
        @Query("sort_asc") sortAsc: Int = 0,
        @Query("media_type") mediaType: String = "all",
        @Query("collection_ids") collectionIds: String = "",
        @Query("concept_ids") conceptIds: String = "",
        @Query("album") album: String = "",
        /** Only what a grid shows (no item text, no persons): the viewer asks for the item itself. */
        @Query("light") light: Boolean = true,
        /** The search filters ([com.iris.app.data.model.SearchFilters.toQuery]). */
        @QueryMap filters: Map<String, String> = emptyMap()
    ): RecordsResponse

    @GET("api/search/facets")
    suspend fun getSearchFacets(): com.iris.app.data.model.SearchFacets

    @GET("api/albums/smart")
    suspend fun getSmartAlbums(): com.iris.app.data.model.SmartAlbumsResponse

    @GET("api/records/on-this-day")
    suspend fun getOnThisDay(
        @Query("date") date: String,
        @Query("per_year") perYear: Int = 12,
        @Query("light") light: Boolean = true
    ): com.iris.app.data.model.OnThisDayResponse

    @GET("api/records/{idx}")
    suspend fun getRecordDetail(
        @Path("idx") idx: Int,
        @Query("db_id") dbId: Int? = null
    ): MediaRecord

    @GET("api/records/timeline")
    suspend fun getTimeline(
        @Query("media_type") mediaType: String = "all",
        @Query("granularity") granularity: String = "day",
    ): com.iris.app.data.model.TimelineResponse

    /** Makes an item of the album its cover; dbId 0 goes back to the newest item. */
    @FormUrlEncoded
    @POST("api/collections/{id}/cover")
    suspend fun setCollectionCover(
        @Path("id") collectionId: Int,
        @Field("db_id") dbId: Int
    ): Map<String, Boolean>

    /** Adds items to an album; db ids comma-separated. Returns how many were new to it. */
    @FormUrlEncoded
    @POST("api/collections/{id}/members")
    suspend fun addCollectionMembers(
        @Path("id") collectionId: Int,
        @Field("db_ids") dbIds: String
    ): com.iris.app.data.model.CollectionMembersAdded

    @FormUrlEncoded
    @POST("api/collections/{id}/members/remove")
    suspend fun removeCollectionMembers(
        @Path("id") collectionId: Int,
        @Field("db_ids") dbIds: String
    ): Map<String, Boolean>

    @FormUrlEncoded
    @POST("api/records/{idx}/rename")
    suspend fun renameRecord(
        @Path("idx") idx: Int,
        @Field("name") name: String
    ): Map<String, String>

    @FormUrlEncoded
    @POST("api/records/{idx}/favorite")
    suspend fun setFavorite(
        @Path("idx") idx: Int,
        @Field("favorite") favorite: Boolean
    ): Map<String, Boolean>

    @GET("api/favorites")
    suspend fun getFavorites(
        @Query("page") page: Int = 1,
        @Query("per_page") perPage: Int = 60,
        @Query("light") light: Boolean = true
    ): RecordsResponse

    @GET("api/documents")
    suspend fun getDocumentKinds(): com.iris.app.data.model.DocumentKinds

    @GET("api/documents/{kind}")
    suspend fun getDocuments(
        @Path("kind") kind: String,
        @Query("page") page: Int = 1,
        @Query("per_page") perPage: Int = 60,
        @Query("light") light: Boolean = true
    ): RecordsResponse

    @GET("api/trash/items")
    suspend fun getTrash(
        @Query("before") before: Int? = null,
        @Query("limit") limit: Int = 60
    ): com.iris.app.data.model.TrashPage

    @POST("api/trash/restore")
    suspend fun restoreTrash(
        @Body request: com.iris.app.data.model.RestoreTrashRequest
    ): com.iris.app.data.model.RestoreTrashResponse

    /** Which of these contents the library holds; reserves and sends nothing. */
    @POST("api/sync/known")
    suspend fun knownHashes(
        @Body request: com.iris.app.data.model.KnownHashesRequest
    ): com.iris.app.data.model.KnownHashesResponse

    /** Which of these file sizes some content of the library has; a file of another size cannot be known. */
    @POST("api/sync/known-sizes")
    suspend fun knownSizes(
        @Body request: com.iris.app.data.model.KnownSizesRequest
    ): com.iris.app.data.model.KnownSizesResponse

    @FormUrlEncoded
    @POST("api/trash")
    suspend fun moveToTrash(
        @Field("db_ids") dbIds: String
    ): com.iris.app.data.model.TrashResponse

    @GET("api/records/{idx}/metadata")
    suspend fun getRecordMetadata(
        @Path("idx") idx: Int,
        @Query("db_id") dbId: Int? = null
    ): RecordMetadataResponse

    @GET("api/search")
    suspend fun searchText(
        @Query("q") query: String,
        @Query("top_k") topK: Int = 50,
        @Query("threshold") threshold: Float = 0.15f,
        @Query("balance") balance: Float = 0.5f,
        @Query("text_bonus") textBonus: Float = 1.0f,
        @Query("lexical_weight") lexicalWeight: Float = 0.25f,
        @Query("translate") translate: Boolean = true,
        @Query("media_type") mediaType: String = "all",
        @Query("collection_ids") collectionIds: String = "",
        @Query("concept_ids") conceptIds: String = "",
        /** Only what a grid shows (no item text, no persons): the viewer asks for the item itself. */
        @Query("light") light: Boolean = true,
        @QueryMap filters: Map<String, String> = emptyMap()
    ): SearchResponse

    /** Fast word search over OCR, Iris's notes, and file names (no search model needed). */
    @GET("api/search/words")
    suspend fun searchWords(
        @Query("q") query: String,
        @Query("fields") fields: String = "all",
        @Query("top_k") topK: Int = 50,
        @Query("media_type") mediaType: String = "all",
        @Query("collection_ids") collectionIds: String = "",
        @Query("concept_ids") conceptIds: String = "",
        /** Only what a grid shows (no item text, no persons): the viewer asks for the item itself. */
        @Query("light") light: Boolean = true,
        @QueryMap filters: Map<String, String> = emptyMap()
    ): SearchResponse

    /** Search Iris's notes by meaning (synonyms), when enabled on the server. */
    @GET("api/search/meaning")
    suspend fun searchMeaning(
        @Query("q") query: String,
        @Query("strict") strict: Boolean = true,
        @Query("top_k") topK: Int = 50,
        @Query("media_type") mediaType: String = "all",
        @Query("collection_ids") collectionIds: String = "",
        @Query("concept_ids") conceptIds: String = "",
        /** Only what a grid shows (no item text, no persons): the viewer asks for the item itself. */
        @Query("light") light: Boolean = true,
        @QueryMap filters: Map<String, String> = emptyMap()
    ): SearchResponse

    @GET("api/search/filename")
    suspend fun searchFilename(
        @Query("q") query: String,
        @Query("top_k") topK: Int = 50,
        @Query("media_type") mediaType: String = "all",
        @Query("collection_ids") collectionIds: String = "",
        @Query("concept_ids") conceptIds: String = "",
        /** Only what a grid shows (no item text, no persons): the viewer asks for the item itself. */
        @Query("light") light: Boolean = true,
        @QueryMap filters: Map<String, String> = emptyMap()
    ): SearchResponse

    @Multipart
    @POST("api/search/image")
    suspend fun searchImage(
        @Part file: MultipartBody.Part,
        @Part("top_k") topK: RequestBody,
        @Part("threshold") threshold: RequestBody,
        @Part("balance") balance: RequestBody,
        @Part("text_bonus") textBonus: RequestBody,
        @Part("lexical_weight") lexicalWeight: RequestBody,
        @Part("media_type") mediaType: RequestBody,
        @Part("light") light: RequestBody,
    ): SearchResponse

    @Multipart
    @POST("api/search/face")
    suspend fun searchFace(
        @Part file: MultipartBody.Part,
        @Part("top_k") topK: RequestBody,
        @Part("light") light: RequestBody,
    ): SearchResponse

    @GET("api/search/similar/{idx}")
    suspend fun searchSimilar(
        @Path("idx") idx: Int,
        @Query("top_k") topK: Int = 30,
        @Query("db_id") dbId: Int? = null,
        /** "first" is a quick approximate answer; "full" the exact one. */
        @Query("stage") stage: String = "full",
        /** Only what a grid shows (no item text, no persons): the viewer asks for the item itself. */
        @Query("light") light: Boolean = true,
    ): SearchResponse

    /** The person is about to search: the server loads the search model ahead. */
    @POST("api/search/warm")
    suspend fun warmSearch(): retrofit2.Response<okhttp3.ResponseBody>

    @GET("api/search/random")
    suspend fun searchRandom(
        @Query("n") count: Int = 24,
        /** Only what a grid shows (no item text, no persons): the viewer asks for the item itself. */
        @Query("light") light: Boolean = true,
    ): SearchResponse

    @GET("api/persons")
    suspend fun getPersons(
        @Query("include_single") includeSingle: Boolean = false
    ): PersonsResponse

    @FormUrlEncoded
    @POST("api/persons")
    suspend fun createPerson(@Field("name") name: String): com.iris.app.data.model.PersonChangeResponse

    @FormUrlEncoded
    @POST("api/persons/{person_id}/rename")
    suspend fun renamePerson(
        @Path("person_id") personId: Int,
        @Field("name") name: String
    ): com.iris.app.data.model.PersonChangeResponse

    @FormUrlEncoded
    @POST("api/persons/merge")
    suspend fun mergePersons(
        @Field("source_id") sourceId: Int,
        @Field("target_id") targetId: Int
    ): com.iris.app.data.model.PersonChangeResponse

    @POST("api/persons/{person_id}/delete")
    suspend fun deletePerson(@Path("person_id") personId: Int): com.iris.app.data.model.PersonChangeResponse

    @GET("api/records/{idx}/faces")
    suspend fun getRecordFaces(
        @Path("idx") idx: Int,
        @Query("db_id") dbId: Int? = null,
    ): com.iris.app.data.model.RecordFacesResponse

    /** Puts a face on a person by hand; grouping never moves it again. */
    @FormUrlEncoded
    @POST("api/faces/{face_id}/person")
    suspend fun assignFace(
        @Path("face_id") faceId: Int,
        @Field("person_id") personId: Int
    ): com.iris.app.data.model.PersonChangeResponse

    /** "Not this person": grouping never puts this face back on them. */
    @POST("api/faces/{face_id}/reject")
    suspend fun rejectFace(@Path("face_id") faceId: Int): com.iris.app.data.model.PersonChangeResponse

    /** Marks a person on media by hand, also where no face of theirs was found. */
    @POST("api/persons/{person_id}/media/add")
    suspend fun addPersonMedia(
        @Path("person_id") personId: Int,
        @Body request: com.iris.app.data.model.PersonMediaIdsRequest
    ): com.iris.app.data.model.PersonChangeResponse

    /** "Not this person" for whole media: faces refused, marks removed. */
    @POST("api/persons/{person_id}/media/remove")
    suspend fun removePersonMedia(
        @Path("person_id") personId: Int,
        @Body request: com.iris.app.data.model.PersonMediaIdsRequest
    ): com.iris.app.data.model.PersonChangeResponse

    @GET("api/persons/{person_id}/media")
    suspend fun getPersonMedia(
        @Path("person_id") personId: Int,
        @Query("limit") limit: Int = 5000,
        /** Only what a grid shows (no item text, no persons): the viewer asks for the item itself. */
        @Query("light") light: Boolean = true,
    ): PersonMediaResponse

    @FormUrlEncoded
    @POST("api/collections")
    suspend fun createCollection(@Field("name") name: String): com.iris.app.data.model.AlbumChangeResponse

    @FormUrlEncoded
    @POST("api/collections/{id}/rename")
    suspend fun renameCollection(
        @Path("id") collectionId: Int,
        @Field("name") name: String
    ): com.iris.app.data.model.AlbumChangeResponse

    /** Removes the album; its photos stay in the library. */
    @POST("api/collections/{id}/delete")
    suspend fun deleteCollection(@Path("id") collectionId: Int): com.iris.app.data.model.AlbumChangeResponse

    /** Every item with a face like this one, closest first. */
    @GET("api/search/face/by-face/{face_id}")
    suspend fun searchByFace(
        @Path("face_id") faceId: Int,
        @Query("top_k") topK: Int = 200,
        @Query("light") light: Boolean = true,
    ): SearchResponse

    /** Groups of equal or nearly equal items. */
    @GET("api/duplicates")
    suspend fun getDuplicates(
        @Query("threshold") threshold: Float,
    ): com.iris.app.data.model.DuplicatesResponse

    @GET("api/collections")
    suspend fun getCollections(): CollectionsResponse

    @GET("api/collections/{col_id}/members")
    suspend fun getCollectionMembers(
        @Path("col_id") collectionId: Int,
        /** Only what a grid shows (no item text, no persons): the viewer asks for the item itself. */
        @Query("light") light: Boolean = true,
    ): CollectionMembersResponse

    @GET("api/concepts")
    suspend fun getConcepts(): ConceptsResponse

    // ── Shared spaces ────────────────────────────────────────────────────

    @GET("api/spaces")
    suspend fun getSpaces(): SpacesResponse

    @POST("api/spaces")
    suspend fun createSpace(@Body request: CreateSpaceRequest): SpaceResponse

    @GET("api/spaces/{space_id}")
    suspend fun getSpace(@Path("space_id") spaceId: Int): SpaceResponse

    @GET("api/spaces/{space_id}/items")
    suspend fun getSpaceItems(
        @Path("space_id") spaceId: Int,
        @Query("limit") limit: Int = 60,
        @Query("before") before: Int? = null
    ): SpaceItemsResponse

    @POST("api/spaces/{space_id}/items")
    suspend fun addSpaceItem(
        @Path("space_id") spaceId: Int,
        @Body request: AddSpaceItemRequest
    ): AddSpaceItemResponse

    @POST("api/spaces/{space_id}/items/{item_id}/save")
    suspend fun saveSpaceItem(
        @Path("space_id") spaceId: Int,
        @Path("item_id") itemId: Int
    ): SaveSpaceItemResponse

    @DELETE("api/spaces/{space_id}/items/{item_id}")
    suspend fun removeSpaceItem(
        @Path("space_id") spaceId: Int,
        @Path("item_id") itemId: Int
    ): Response<Unit>

    @GET("api/spaces/{space_id}/search")
    suspend fun searchSpace(
        @Path("space_id") spaceId: Int,
        @Query("q") query: String,
        @Query("limit") limit: Int = 60
    ): SpaceSearchResponse

    @GET("api/spaces/{space_id}/albums")
    suspend fun getSpaceAlbums(@Path("space_id") spaceId: Int): SpaceAlbumsResponse

    @GET("api/spaces/{space_id}/albums/{album_id}/items")
    suspend fun getSpaceAlbumItems(
        @Path("space_id") spaceId: Int,
        @Path("album_id") albumId: Int,
        @Query("limit") limit: Int = 60,
        @Query("before") before: Int? = null
    ): SpaceItemsResponse

    @GET("api/spaces/{space_id}/members")
    suspend fun getSpaceMembers(@Path("space_id") spaceId: Int): SpaceMembersResponse

    @DELETE("api/spaces/{space_id}/members/{user_id}")
    suspend fun removeSpaceMember(
        @Path("space_id") spaceId: Int,
        @Path("user_id") userId: Int
    ): Response<Unit>
}

package com.iris.app.ui.screens.persons

import com.iris.app.ui.state.userMessage
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.iris.app.R
import com.iris.app.data.LibraryChanges
import com.iris.app.data.model.MediaRecord
import com.iris.app.data.model.Person
import com.iris.app.data.repository.IrisRepository
import com.iris.app.ui.text.appString
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

data class PersonsUiState(
    val persons: List<Person> = emptyList(),
    val isLoading: Boolean = false,
    val isRefreshing: Boolean = false,
    val error: String? = null
)

data class PersonMediaUiState(
    val personId: Int,
    val personName: String = "",
    val media: List<MediaRecord> = emptyList(),
    val total: Int = 0,
    val isLoading: Boolean = false,
    val error: String? = null
)

class PersonsViewModel(
    private val repository: IrisRepository
) : ViewModel() {

    private val _uiState = MutableStateFlow(PersonsUiState())
    val uiState: StateFlow<PersonsUiState> = _uiState.asStateFlow()

    init {
        val initialSession = repository.credentialsStore.sessionIdentity.value
        if (initialSession != null) loadPersons()
        viewModelScope.launch {
            var previousSession = initialSession
            repository.credentialsStore.sessionIdentity.collect { identity ->
                if (identity == previousSession) return@collect
                previousSession = identity
                if (identity == null) _uiState.value = PersonsUiState(error = appString(R.string.error_auth_required_backup))
                else {
                    _uiState.value = PersonsUiState()
                    loadPersons()
                }
            }
        }
    }

    fun loadPersons(isRefresh: Boolean = false) {
        val requestedSession = repository.credentialsStore.sessionIdentity.value ?: return
        viewModelScope.launch {
            _uiState.update { it.copy(isLoading = !isRefresh, isRefreshing = isRefresh, error = null) }
            repository.getPersons().onSuccess { list ->
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update {
                    it.copy(
                        persons = list,
                        isLoading = false,
                        isRefreshing = false,
                        error = null
                    )
                }
            }.onFailure { ex ->
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onFailure
                _uiState.update {
                    it.copy(
                        isLoading = false,
                        isRefreshing = false,
                        error = userMessage(ex, appString(R.string.persons_error_load))
                    )
                }
            }
        }
    }

    class Factory(private val repository: IrisRepository) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return PersonsViewModel(repository) as T
        }
    }
}

class PersonMediaViewModel(
    private val personId: Int,
    private val initialPersonName: String,
    private val repository: IrisRepository
) : ViewModel() {

    private val _uiState = MutableStateFlow(
        PersonMediaUiState(personId = personId, personName = initialPersonName)
    )
    val uiState: StateFlow<PersonMediaUiState> = _uiState.asStateFlow()

    init {
        val initialSession = repository.credentialsStore.sessionIdentity.value
        if (initialSession != null) loadMedia()
        viewModelScope.launch {
            var previousSession = initialSession
            repository.credentialsStore.sessionIdentity.collect { identity ->
                if (identity == previousSession) return@collect
                previousSession = identity
                if (identity == null) clearPrivateState()
                else {
                    _uiState.value = PersonMediaUiState(personId, initialPersonName)
                    loadMedia()
                }
            }
        }
    }

    init {
        viewModelScope.launch {
            LibraryChanges.trashed.collect { gone ->
                _uiState.update { state ->
                    val kept = state.media.filterNot { it.dbId in gone }
                    state.copy(media = kept, total = (state.total - (state.media.size - kept.size)).coerceAtLeast(0))
                }
            }
        }
    }

    fun loadMedia() {
        val requestedSession = repository.credentialsStore.sessionIdentity.value ?: run {
            clearPrivateState()
            return
        }
        viewModelScope.launch {
            _uiState.update { it.copy(isLoading = true, error = null) }
            repository.getPersonMedia(personId).onSuccess { resp ->
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onSuccess
                _uiState.update {
                    it.copy(
                        personName = resp.personName.ifBlank { initialPersonName },
                        media = resp.results,
                        total = resp.total,
                        isLoading = false,
                        error = null
                    )
                }
            }.onFailure { ex ->
                if (repository.credentialsStore.sessionIdentity.value != requestedSession) return@onFailure
                _uiState.update {
                    it.copy(
                        isLoading = false,
                        error = userMessage(ex, appString(R.string.person_media_error_load_person))
                    )
                }
            }
        }
    }

    private fun clearPrivateState() {
        _uiState.value = PersonMediaUiState(personId = personId, personName = "", error = appString(R.string.error_auth_required_backup))
    }

    /** "Not this person" for [dbIds]: they leave, and grouping learns it. Returns how many left. */
    suspend fun removeMedia(dbIds: List<Int>): Result<Int> =
        repository.removePersonMedia(personId, dbIds).onSuccess { loadMedia() }

    suspend fun rename(name: String): Result<Unit> =
        repository.renamePerson(personId, name).onSuccess {
            _uiState.update { it.copy(personName = name.trim()) }
        }

    /** This person is [targetId]: everything moves there and this one stops existing. */
    suspend fun mergeInto(targetId: Int): Result<Unit> = repository.mergePersons(personId, targetId)

    suspend fun delete(): Result<Unit> = repository.deletePerson(personId)

    class Factory(
        private val personId: Int,
        private val personName: String,
        private val repository: IrisRepository
    ) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            return PersonMediaViewModel(personId, personName, repository) as T
        }
    }
}

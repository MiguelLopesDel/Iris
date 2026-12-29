package com.iris.app.ui.navigation

import android.net.Uri
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.ui.platform.LocalLayoutDirection
import androidx.compose.foundation.layout.calculateStartPadding
import androidx.compose.foundation.layout.calculateEndPadding
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Face
import androidx.compose.material.icons.filled.Folder
import androidx.compose.material.icons.filled.Group
import androidx.compose.material.icons.filled.PhotoLibrary
import androidx.compose.material.icons.filled.Search
import androidx.compose.material.icons.outlined.Face
import androidx.compose.material.icons.outlined.Folder
import androidx.compose.material.icons.outlined.Group
import androidx.compose.material.icons.outlined.PhotoLibrary
import androidx.compose.material.icons.outlined.Search
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.ui.res.stringResource
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.compose.runtime.withFrameNanos
import com.iris.app.R
import com.iris.app.ui.text.appString
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.withContext
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.navigation.NavGraph.Companion.findStartDestination
import androidx.navigation.NavHostController
import androidx.navigation.NavType
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.currentBackStackEntryAsState
import androidx.navigation.navArgument
import com.iris.app.IrisApplication
import com.iris.app.data.sync.MediaSyncWorker
import com.iris.app.ui.screens.collections.CollectionMediaScreen
import com.iris.app.ui.screens.collections.CollectionMediaViewModel
import com.iris.app.ui.screens.collections.CollectionsScreen
import com.iris.app.ui.screens.collections.CollectionsViewModel
import com.iris.app.ui.screens.detail.MediaDetailScreen
import com.iris.app.ui.screens.detail.MediaDetailViewModel
import com.iris.app.ui.screens.detail.ViewerDetailPoolViewModel
import com.iris.app.ui.screens.detail.ViewerItem
import com.iris.app.ui.screens.detail.ViewerSequence
import com.iris.app.ui.screens.detail.ViewerSource
import com.iris.app.data.local.DeviceMediaDetails
import com.iris.app.data.local.DeviceName
import com.iris.app.ui.screens.search.PendingSearch
import com.iris.app.ui.screens.gallery.GalleryScreen
import com.iris.app.ui.screens.gallery.GalleryViewModel
import com.iris.app.ui.screens.gallery.dayTitle
import com.iris.app.ui.screens.persons.PersonMediaScreen
import com.iris.app.ui.screens.persons.PersonMediaViewModel
import com.iris.app.ui.screens.persons.PersonsScreen
import com.iris.app.ui.screens.persons.PersonsViewModel
import com.iris.app.ui.screens.search.SearchScreen
import com.iris.app.ui.screens.search.SearchViewModel
import com.iris.app.ui.screens.spaces.SpaceScreen
import com.iris.app.ui.screens.spaces.SpaceViewModel
import com.iris.app.ui.screens.spaces.SpacesScreen
import com.iris.app.ui.screens.spaces.SpacesViewModel
import com.iris.app.ui.screens.sync.SyncScreen
import com.iris.app.ui.screens.sync.SyncViewModel
import androidx.compose.material.icons.filled.CloudUpload
import androidx.compose.material.icons.outlined.CloudUpload
import com.iris.app.ui.screens.settings.SettingsScreen
import com.iris.app.ui.screens.settings.SettingsViewModel
import com.iris.app.ui.theme.IrisOnAccent
import com.iris.app.ui.theme.IrisAccent
import com.iris.app.ui.theme.IrisBackground
import com.iris.app.ui.theme.IrisSurface
import com.iris.app.ui.theme.IrisTextMuted
import com.iris.app.ui.theme.IrisTextSoft
import com.iris.app.performance.Metric

data class BottomNavItem(
    val route: String,
    val label: String,
    val selectedIcon: ImageVector,
    val unselectedIcon: ImageVector
)

@Composable
fun IrisNavGraph(
    navController: NavHostController,
    application: IrisApplication
) {
    val navBackStackEntry by navController.currentBackStackEntryAsState()
    val currentDestination = navBackStackEntry?.destination
    val navigationFinishes = remember { mutableMapOf<String, () -> Unit>() }

    // A pairing link opened from outside the app is confirmed in Settings.
    val pendingPairing by application.pairingRequests.collectAsStateWithLifecycle()
    LaunchedEffect(pendingPairing) {
        if (pendingPairing != null && currentDestination?.route != NavRoute.Settings.route) {
            navController.navigate(NavRoute.Settings.route) { launchSingleTop = true }
        }
    }
    val previousSession = remember(application.credentialsStore) {
        mutableStateOf(application.credentialsStore.sessionIdentity.value)
    }

    // Leaving a private screen immediately on logout prevents an already-open
    // viewer/detail route from continuing to display authenticated media.
    LaunchedEffect(application.credentialsStore) {
        application.credentialsStore.sessionIdentity.collect { identity ->
            val changed = identity != previousSession.value
            previousSession.value = identity
            val route = navController.currentDestination?.route
            if ((changed || identity == null) && route != null && route !in setOf(
                    NavRoute.Gallery.route,
                    NavRoute.Sync.route,
                    NavRoute.Settings.route,
            )
            ) {
                withContext(Dispatchers.Main.immediate) {
                    navController.navigate(NavRoute.Gallery.route) {
                        popUpTo(navController.graph.findStartDestination().id) {
                            inclusive = false
                            saveState = false
                        }
                        launchSingleTop = true
                        restoreState = false
                    }
                }
            }
        }
    }

    // Three places, as people expect of a photo app: the photos, the albums
    // (shared groups and people live there too) and search. Backup is a status
    // in the gallery's top bar rather than a destination of its own.
    val bottomNavItems = listOf(
        BottomNavItem(
            route = NavRoute.Gallery.route,
            label = stringResource(R.string.nav_gallery),
            selectedIcon = Icons.Filled.PhotoLibrary,
            unselectedIcon = Icons.Outlined.PhotoLibrary
        ),
        BottomNavItem(
            route = NavRoute.Collections.route,
            label = stringResource(R.string.nav_albums),
            selectedIcon = Icons.Filled.Folder,
            unselectedIcon = Icons.Outlined.Folder
        ),
        BottomNavItem(
            route = NavRoute.Search.route,
            label = stringResource(R.string.nav_search),
            selectedIcon = Icons.Filled.Search,
            unselectedIcon = Icons.Outlined.Search
        )
    )

    LaunchedEffect(currentDestination?.route) {
        val route = currentDestination?.route ?: return@LaunchedEffect
        withFrameNanos {
            navigationFinishes.remove(route)?.invoke()
        }
    }

    // Hide bottom navigation bar on detail screens or settings
    val showBottomBar = bottomNavItems.any { it.route == currentDestination?.route }

    val fullBleed = currentDestination?.route in setOf(NavRoute.Detail.route, NavRoute.LocalMediaDetail.route)
    Scaffold(
        bottomBar = {
            if (showBottomBar) {
                NavigationBar(
                    containerColor = IrisSurface,
                    contentColor = IrisAccent
                ) {
                    bottomNavItems.forEach { item ->
                        val selected = currentDestination?.route == item.route
                        NavigationBarItem(
                            selected = selected,
                            onClick = {
                                if (selected) return@NavigationBarItem
                                navigationFinishes[item.route] = application.performanceMonitor.begin(
                                    item.navigationMetric()
                                )
                                navController.navigateToTab(item.route)
                            },
                            icon = {
                                Icon(
                                    imageVector = if (selected) item.selectedIcon else item.unselectedIcon,
                                    contentDescription = item.label
                                )
                            },
                            label = { Text(item.label) },
                            colors = NavigationBarItemDefaults.colors(
                                selectedIconColor = IrisOnAccent,
                                selectedTextColor = IrisAccent,
                                indicatorColor = IrisAccent,
                                unselectedIconColor = IrisTextSoft,
                                unselectedTextColor = IrisTextMuted
                            )
                        )
                    }
                }
            }
        },
        containerColor = IrisBackground
    ) { scaffoldPadding ->
        // The viewers draw the photo edge to edge, under the status bar, as a
        // gallery does; their own bars pad for it.
        val layoutDirection = LocalLayoutDirection.current
        val paddingValues = if (fullBleed) {
            PaddingValues(
                start = scaffoldPadding.calculateStartPadding(layoutDirection),
                end = scaffoldPadding.calculateEndPadding(layoutDirection),
            )
        } else {
            scaffoldPadding
        }
        NavHost(
            navController = navController,
            startDestination = NavRoute.Gallery.route,
            // Consumed, so a screen asking for status or navigation bar padding
            // (the viewers' bars) does not add it a second time.
            modifier = Modifier
                .padding(paddingValues)
                .consumeWindowInsets(paddingValues)
        ) {
            composable(NavRoute.Gallery.route) {
                val viewModel: GalleryViewModel = viewModel(
                    factory = GalleryViewModel.Factory(
                        application.irisRepository,
                        application.performanceMonitor,
                        application.galleryDataSource,
                        application.settingsRepository,
                        com.iris.app.data.local.DeviceMediaChanges.of(application.contentResolver),
                    )
                )
                GalleryScreen(
                    viewModel = viewModel,
                    onMediaClick = { index ->
                        navController.openServerMedia(viewModel.uiState.value.records, index, viewModel.viewerSource())
                    },
                    onMemoryClick = { days -> navController.navigate(NavRoute.DayMedia.createRoute(days)) },
                    onDeviceMediaClick = { uri ->
                        // The phone's own items page along with Iris's, in the grid's order.
                        ViewerSequence.setRecords(viewModel.uiState.value.records, viewModel.viewerSource())
                        navController.navigate(NavRoute.LocalMediaDetail.createRoute(uri))
                    },
                    onBackupClick = {
                        navController.navigate(NavRoute.Sync.route) { launchSingleTop = true }
                    },
                    onLoginClick = {
                        navController.navigate(NavRoute.Sync.route) { launchSingleTop = true }
                    }
                )
            }

            composable(
                route = NavRoute.LocalMediaDetail.route,
                arguments = listOf(navArgument("mediaUri") { type = NavType.StringType })
            ) { backStackEntry ->
                val mediaUri = backStackEntry.arguments?.getString("mediaUri").orEmpty()
                Viewer(ViewerItem.Device(mediaUri), navController, application)
            }

            composable(NavRoute.Search.route) {
                val viewModel: SearchViewModel = viewModel(
                    factory = SearchViewModel.Factory(
                        application.irisRepository, application.settingsRepository, application.phoneSearch
                    )
                )
                // Text handed over from a photo ("Buscar no Iris") runs as the query.
                LaunchedEffect(Unit) { PendingSearch.take()?.let(viewModel::onQueryChange) }
                SearchScreen(
                    viewModel = viewModel,
                    onMediaClick = { index ->
                        navController.openServerMedia(viewModel.uiState.value.allResults, index)
                    },
                    onDeviceMediaClick = { uri ->
                        ViewerSequence.setRecords(viewModel.uiState.value.allResults)
                        navController.navigate(NavRoute.LocalMediaDetail.createRoute(uri))
                    }
                )
            }

            composable(NavRoute.Persons.route) {
                val viewModel: PersonsViewModel = viewModel(
                    factory = PersonsViewModel.Factory(application.irisRepository)
                )
                PersonsScreen(
                    viewModel = viewModel,
                    onBack = { navController.safePopBackStack() },
                    onPersonClick = { personId, personName ->
                        navController.navigate(NavRoute.PersonMedia.createRoute(personId, personName))
                    }
                )
            }

            composable(
                route = NavRoute.PersonMedia.route,
                arguments = listOf(
                    navArgument("personId") { type = NavType.IntType },
                    navArgument("personName") {
                        type = NavType.StringType
                        defaultValue = ""
                    }
                )
            ) { backStackEntry ->
                val personId = backStackEntry.arguments?.getInt("personId") ?: 0
                val personName = backStackEntry.arguments?.getString("personName") ?: ""
                val viewModel: PersonMediaViewModel = viewModel(
                    key = "person_$personId",
                    factory = PersonMediaViewModel.Factory(personId, personName, application.irisRepository)
                )
                PersonMediaScreen(
                    viewModel = viewModel,
                    onBack = { navController.safePopBackStack() },
                    onMediaClick = { index ->
                        navController.openServerMedia(viewModel.uiState.value.media, index)
                    }
                )
            }

            composable(NavRoute.Collections.route) {
                val viewModel: CollectionsViewModel = viewModel(
                    factory = CollectionsViewModel.Factory(application.irisRepository)
                )
                CollectionsScreen(
                    viewModel = viewModel,
                    onCollectionClick = { colId, colName ->
                        navController.navigate(NavRoute.CollectionMedia.createRoute(colId, colName))
                    },
                    onPeopleClick = { navController.navigate(NavRoute.Persons.route) },
                    onGroupsClick = { navController.navigate(NavRoute.Spaces.route) },
                    onTrashClick = { navController.navigate(NavRoute.Trash.route) },
                    onDocumentsClick = { navController.navigate(NavRoute.Documents.route) },
                    onDuplicatesClick = { navController.navigate(NavRoute.Duplicates.route) },
                    onDeviceFoldersClick = { navController.navigate(NavRoute.DeviceFolders.route) },
                    onSmartAlbumClick = { key, name ->
                        if (key == "all") navController.navigateToTab(NavRoute.Gallery.route)
                        else navController.navigate(NavRoute.SmartAlbum.createRoute(key, name))
                    }
                )
            }

            composable(
                route = NavRoute.CollectionMedia.route,
                arguments = listOf(
                    navArgument("collectionId") { type = NavType.IntType },
                    navArgument("collectionName") {
                        type = NavType.StringType
                        defaultValue = ""
                    }
                )
            ) { backStackEntry ->
                val colId = backStackEntry.arguments?.getInt("collectionId") ?: 0
                val colName = backStackEntry.arguments?.getString("collectionName") ?: ""
                val viewModel: CollectionMediaViewModel = viewModel(
                    key = "col_$colId",
                    factory = CollectionMediaViewModel.Factory(
                        colId,
                        colName,
                        application.irisRepository,
                        application.performanceMonitor
                    )
                )
                CollectionMediaScreen(
                    viewModel = viewModel,
                    onBack = { navController.safePopBackStack() },
                    onMediaClick = { index ->
                        navController.openServerMedia(viewModel.uiState.value.members, index, viewModel.viewerSource())
                    }
                )
            }

            composable(
                route = NavRoute.SmartAlbum.route,
                arguments = listOf(
                    navArgument("key") { type = NavType.StringType },
                    navArgument("name") {
                        type = NavType.StringType
                        defaultValue = ""
                    }
                )
            ) { backStackEntry ->
                val key = backStackEntry.arguments?.getString("key") ?: ""
                val name = backStackEntry.arguments?.getString("name") ?: ""
                val viewModel: CollectionMediaViewModel = viewModel(
                    key = "smart_$key",
                    factory = CollectionMediaViewModel.Factory(
                        0,
                        name,
                        application.irisRepository,
                        application.performanceMonitor,
                        smartAlbum = key
                    )
                )
                CollectionMediaScreen(
                    viewModel = viewModel,
                    onBack = { navController.safePopBackStack() },
                    onMediaClick = { index ->
                        navController.openServerMedia(viewModel.uiState.value.members, index, viewModel.viewerSource())
                    }
                )
            }

            composable(
                route = NavRoute.SubjectMedia.route,
                arguments = listOf(
                    navArgument("name") {
                        type = NavType.StringType
                        defaultValue = ""
                    }
                )
            ) { backStackEntry ->
                val subject = backStackEntry.arguments?.getString("name").orEmpty()
                val viewModel: CollectionMediaViewModel = viewModel(
                    key = "subject_$subject",
                    factory = CollectionMediaViewModel.Factory(
                        0, subject, application.irisRepository, application.performanceMonitor,
                        listing = { page -> application.irisRepository.getSubjectPage(subject, page) }
                    )
                )
                CollectionMediaScreen(
                    viewModel = viewModel,
                    onBack = { navController.safePopBackStack() },
                    onMediaClick = { index ->
                        navController.openServerMedia(viewModel.uiState.value.members, index, viewModel.viewerSource())
                    }
                )
            }

            composable(
                route = NavRoute.DayMedia.route,
                arguments = listOf(
                    navArgument("from") { type = NavType.StringType },
                    navArgument("to") { type = NavType.StringType }
                )
            ) { backStackEntry ->
                val from = backStackEntry.arguments?.getString("from").orEmpty()
                val to = backStackEntry.arguments?.getString("to").orEmpty()
                val viewModel: CollectionMediaViewModel = viewModel(
                    key = "day_$from",
                    factory = CollectionMediaViewModel.Factory(
                        0, dayTitle(from), application.irisRepository, application.performanceMonitor,
                        listing = { page -> application.irisRepository.getDaysPage(from, to, page) }
                    )
                )
                CollectionMediaScreen(
                    viewModel = viewModel,
                    onBack = { navController.safePopBackStack() },
                    onMediaClick = { index ->
                        navController.openServerMedia(viewModel.uiState.value.members, index, viewModel.viewerSource())
                    }
                )
            }

            composable(
                route = NavRoute.Detail.route,
                arguments = listOf(
                    navArgument("recordIndex") { type = NavType.IntType },
                    navArgument("dbId") {
                        type = NavType.IntType
                        defaultValue = -1
                    }
                )
            ) { backStackEntry ->
                val recordIndex = backStackEntry.arguments?.getInt("recordIndex") ?: 0
                val dbId = backStackEntry.arguments?.getInt("dbId")?.takeIf { it > 0 }
                Viewer(ViewerItem.Server(recordIndex, dbId = dbId), navController, application)
            }

            composable(NavRoute.Spaces.route) {
                val viewModel: SpacesViewModel = viewModel(
                    factory = SpacesViewModel.Factory(application.irisRepository)
                )
                SpacesScreen(
                    viewModel = viewModel,
                    onSpaceClick = { spaceId, spaceName ->
                        navController.navigate(NavRoute.Space.createRoute(spaceId, spaceName))
                    },
                    onBack = { navController.safePopBackStack() }
                )
            }

            composable(
                route = NavRoute.Space.route,
                arguments = listOf(
                    navArgument("spaceId") { type = NavType.IntType },
                    navArgument("spaceName") {
                        type = NavType.StringType
                        defaultValue = ""
                    }
                )
            ) { backStackEntry ->
                val spaceId = backStackEntry.arguments?.getInt("spaceId") ?: 0
                val spaceName = backStackEntry.arguments?.getString("spaceName") ?: ""
                val viewModel: SpaceViewModel = viewModel(
                    key = "space_$spaceId",
                    factory = SpaceViewModel.Factory(spaceId, spaceName, application.irisRepository)
                )
                SpaceScreen(viewModel = viewModel, onBack = { navController.safePopBackStack() })
            }

            composable(NavRoute.Sync.route) {
                val viewModel: SyncViewModel = viewModel(
                    factory = SyncViewModel.Factory(
                        application.irisRepository,
                        application.settingsRepository,
                        application.credentialsStore,
                        MediaSyncWorker.retryPending(application),
                        deviceName = { DeviceName.of(application) },
                    )
                )
                SyncScreen(
                    viewModel = viewModel,
                    onConfigureServer = { navController.navigate(NavRoute.Settings.route) },
                    onBack = { navController.safePopBackStack() }
                )
            }

            composable(NavRoute.DeviceFolders.route) {
                val viewModel: SyncViewModel = viewModel(
                    factory = SyncViewModel.Factory(
                        application.irisRepository,
                        application.settingsRepository,
                        application.credentialsStore,
                        MediaSyncWorker.retryPending(application),
                        deviceName = { DeviceName.of(application) },
                    )
                )
                SyncScreen(
                    viewModel = viewModel,
                    onConfigureServer = { navController.navigate(NavRoute.Settings.route) },
                    onBack = { navController.safePopBackStack() },
                    openFoldersOnStart = true
                )
            }

            composable(
                route = NavRoute.FaceMedia.route,
                arguments = listOf(navArgument("faceId") { type = NavType.IntType })
            ) { backStackEntry ->
                val faceId = backStackEntry.arguments?.getInt("faceId") ?: 0
                val viewModel: CollectionMediaViewModel = viewModel(
                    key = "face_$faceId",
                    factory = CollectionMediaViewModel.Factory(
                        0, androidx.compose.ui.res.stringResource(com.iris.app.R.string.face_media_title),
                        application.irisRepository, application.performanceMonitor,
                        listing = { _ -> application.irisRepository.getSameFacePage(faceId) }
                    )
                )
                CollectionMediaScreen(
                    viewModel = viewModel,
                    onBack = { navController.safePopBackStack() },
                    onMediaClick = { index ->
                        navController.openServerMedia(viewModel.uiState.value.members, index, viewModel.viewerSource())
                    }
                )
            }

            composable(NavRoute.Duplicates.route) {
                com.iris.app.ui.screens.duplicates.DuplicatesScreen(
                    onBack = { navController.safePopBackStack() },
                    onMediaClick = { records, index -> navController.openServerMedia(records, index) }
                )
            }

            composable(NavRoute.Documents.route) {
                com.iris.app.ui.screens.documents.DocumentsScreen(
                    repository = application.irisRepository,
                    onBack = { navController.safePopBackStack() },
                    onKindClick = { kind, title ->
                        navController.navigate(NavRoute.DocumentKind.createRoute(kind, title))
                    }
                )
            }

            composable(
                route = NavRoute.DocumentKind.route,
                arguments = listOf(
                    navArgument("kind") { type = NavType.StringType },
                    navArgument("name") {
                        type = NavType.StringType
                        defaultValue = ""
                    }
                )
            ) { backStackEntry ->
                val kind = backStackEntry.arguments?.getString("kind") ?: ""
                val name = backStackEntry.arguments?.getString("name") ?: ""
                val viewModel: CollectionMediaViewModel = viewModel(
                    key = "doc_$kind",
                    factory = CollectionMediaViewModel.Factory(
                        0, name, application.irisRepository, application.performanceMonitor, documentKind = kind
                    )
                )
                CollectionMediaScreen(
                    viewModel = viewModel,
                    onBack = { navController.safePopBackStack() },
                    onMediaClick = { index ->
                        navController.openServerMedia(viewModel.uiState.value.members, index, viewModel.viewerSource())
                    }
                )
            }

            composable(NavRoute.Trash.route) {
                val viewModel: com.iris.app.ui.screens.trash.TrashViewModel = viewModel(
                    factory = com.iris.app.ui.screens.trash.TrashViewModel.Factory(application.irisRepository)
                )
                com.iris.app.ui.screens.trash.TrashScreen(
                    viewModel = viewModel,
                    onBack = { navController.safePopBackStack() }
                )
            }

            composable(NavRoute.Settings.route) {
                val viewModel: SettingsViewModel = viewModel(
                    factory = SettingsViewModel.Factory(
                        application.settingsRepository,
                        application.irisRepository,
                        application.pairingRequests,
                    )
                )
                SettingsScreen(
                    viewModel = viewModel,
                    performanceMonitor = application.performanceMonitor,
                    onBack = { navController.safePopBackStack() }
                )
            }
        }
    }
}

/**
 * Switches to a bottom-bar tab, keeping each tab's own back stack. Every way into
 * a tab goes through here: a tab pushed with a plain navigate sits above the
 * gallery, so the next switch saves it as the gallery's stack and Galeria
 * reopens it instead of the gallery.
 */
private fun NavHostController.navigateToTab(route: String) {
    navigate(route) {
        popUpTo(graph.findStartDestination().id) {
            saveState = true
        }
        launchSingleTop = true
        restoreState = true
    }
}

private fun BottomNavItem.navigationMetric(): Metric = when (route) {
    NavRoute.Gallery.route -> Metric.NavigationGallery
    NavRoute.Search.route -> Metric.NavigationSearch
    NavRoute.Collections.route -> Metric.NavigationAlbums
    else -> Metric.NavigationGallery
}

private fun NavHostController.openServerMedia(
    records: List<com.iris.app.data.model.MediaRecord>,
    index: Int,
    source: ViewerSource? = null,
) {
    ViewerSequence.setRecords(records, source)
    val dbId = records.firstOrNull { it.index == index && it.deviceUri == null }?.dbId
    navigate(NavRoute.Detail.createRoute(index, dbId))
}

internal fun canPopBackStack(
    currentRoute: String?,
    hasPreviousEntry: Boolean,
    vararg expectedRoutes: String,
): Boolean {
    if (!hasPreviousEntry) return false
    if (expectedRoutes.isEmpty()) return true
    return currentRoute != null && currentRoute in expectedRoutes
}

private fun NavHostController.safePopBackStack(vararg expectedRoutes: String) {
    if (canPopBackStack(currentDestination?.route, previousBackStackEntry != null, *expectedRoutes)) {
        popBackStack()
    }
}

private val VIEWER_ROUTES = setOf(NavRoute.Detail.route, NavRoute.LocalMediaDetail.route)

/** The viewer swipes on past the loaded items: the grid loads them, as when scrolled. */
private fun CollectionMediaViewModel.viewerSource() = ViewerSource(uiState.map { it.members }, ::loadNextPage)

private fun GalleryViewModel.viewerSource() = ViewerSource(uiState.map { it.records }) { loadNextPage() }

/** The media viewer, opened on [start] and paging through [ViewerSequence]. */
@Composable
private fun Viewer(start: ViewerItem, navController: NavHostController, application: IrisApplication) {
    val detailPool: ViewerDetailPoolViewModel = viewModel(
        factory = ViewerDetailPoolViewModel.Factory(application.irisRepository) { uri ->
            DeviceMediaDetails.read(application.contentResolver, Uri.parse(uri))
        }
    )
    MediaDetailScreen(
        start = start,
        viewModelFor = { item -> detailPool.get(item) },
        onBack = { navController.safePopBackStack(NavRoute.Detail.route, NavRoute.LocalMediaDetail.route) },
        onMediaClick = { index, dbId ->
            navController.navigate(NavRoute.Detail.createRoute(index, dbId))
        },
        onPersonClick = { personId, personName ->
            navController.navigate(NavRoute.PersonMedia.createRoute(personId, personName))
        },
        onAlbumClick = { albumId, albumName ->
            navController.navigate(NavRoute.CollectionMedia.createRoute(albumId, albumName))
        },
        onFaceClick = { faceId -> navController.navigate(NavRoute.FaceMedia.createRoute(faceId)) },
        onSubjectClick = { subject -> navController.navigate(NavRoute.SubjectMedia.createRoute(subject)) },
        onSearchText = { text ->
            PendingSearch.set(text)
            // Left behind, a viewer is saved with its tab, which then reopens on the photo.
            while (navController.currentDestination?.route in VIEWER_ROUTES && navController.popBackStack()) Unit
            navController.navigateToTab(NavRoute.Search.route)
        }
    )
}

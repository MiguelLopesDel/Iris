package com.iris.app.ui.screens.collections

import androidx.compose.material.icons.outlined.ContentCopy
import androidx.annotation.StringRes
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.GridItemSpan
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.outlined.Chat
import androidx.compose.material.icons.automirrored.outlined.KeyboardArrowRight
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.Description
import androidx.compose.material.icons.outlined.Download
import androidx.compose.material.icons.outlined.FavoriteBorder
import androidx.compose.material.icons.outlined.Folder
import androidx.compose.material.icons.outlined.Gif
import androidx.compose.material.icons.outlined.Groups
import androidx.compose.material.icons.outlined.MusicNote
import androidx.compose.material.icons.outlined.Person
import androidx.compose.material.icons.outlined.PhoneAndroid
import androidx.compose.material.icons.outlined.PhotoCamera
import androidx.compose.material.icons.outlined.PhotoLibrary
import androidx.compose.material.icons.outlined.Screenshot
import androidx.compose.material.icons.outlined.Videocam
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.iris.app.IrisApplication
import com.iris.app.R
import com.iris.app.data.model.IrisCollection
import com.iris.app.data.model.SmartAlbum
import com.iris.app.ui.theme.IrisBorder
import com.iris.app.ui.theme.IrisSurface
import com.iris.app.ui.theme.IrisSurfaceBright
import com.iris.app.ui.theme.IrisTextMuted
import com.iris.app.ui.theme.IrisTextSoft
import java.text.NumberFormat
import java.util.Locale

const val PINNED_ALBUMS_TAG = "pinned-albums"

/** A smart album's name and icon, by the server's key. */
enum class SmartAlbumKind(val key: String, @StringRes val label: Int, val icon: ImageVector) {
    ALL("all", R.string.album_all, Icons.Outlined.PhotoLibrary),
    CAMERA("camera", R.string.album_camera, Icons.Outlined.PhotoCamera),
    SCREENSHOTS("screenshots", R.string.album_screenshots, Icons.Outlined.Screenshot),
    VIDEOS("videos", R.string.album_videos, Icons.Outlined.Videocam),
    AUDIO("audio", R.string.album_audio, Icons.Outlined.MusicNote),
    WHATSAPP("whatsapp", R.string.album_whatsapp, Icons.AutoMirrored.Outlined.Chat),
    FAVORITES("favorites", R.string.album_favorites, Icons.Outlined.FavoriteBorder),
    DOWNLOADS("downloads", R.string.album_downloads, Icons.Outlined.Download),
    GIFS("gifs", R.string.album_gifs, Icons.Outlined.Gif),
    ;

    companion object {
        fun of(key: String): SmartAlbumKind? = entries.firstOrNull { it.key == key }
    }
}

/**
 * The cards under "Fixado", in the server's order. Albums the app does not
 * know (a newer server) and empty ones are left out, except "Todas" and
 * "Favoritos", which a person looks for even when empty. GIFs go to "Mais".
 */
fun pinnedAlbums(albums: List<SmartAlbum>): List<SmartAlbum> = albums.filter { album ->
    val kind = SmartAlbumKind.of(album.key) ?: return@filter false
    kind != SmartAlbumKind.GIFS && (album.count > 0 || kind == SmartAlbumKind.ALL || kind == SmartAlbumKind.FAVORITES)
}

/** One row of "Mais": a place of the app that is not an album. */
data class MoreEntry(val icon: ImageVector, val label: String, val count: Int?, val onClick: () -> Unit)

@Composable
fun AlbumsOverview(
    smartAlbums: List<SmartAlbum>,
    collections: List<IrisCollection>,
    onSmartAlbumClick: (key: String, name: String) -> Unit,
    onCollectionClick: (Int, String) -> Unit,
    onPeopleClick: () -> Unit,
    onGroupsClick: () -> Unit,
    onDocumentsClick: () -> Unit,
    onDuplicatesClick: () -> Unit = {},
    onDeviceFoldersClick: () -> Unit,
    onTrashClick: () -> Unit,
    /** False while the albums are not known (loading, no server): none is not the same as unknown. */
    albumsKnown: Boolean = true,
) {
    val apiClient = (LocalContext.current.applicationContext as IrisApplication).apiClient
    val pinned = pinnedAlbums(smartAlbums)
    val gifs = smartAlbums.firstOrNull { it.key == SmartAlbumKind.GIFS.key && it.count > 0 }
    val gifsName = stringResource(R.string.album_gifs)
    val more = listOfNotNull(
        MoreEntry(Icons.Outlined.Person, stringResource(R.string.collections_tab_people), null, onPeopleClick),
        MoreEntry(Icons.Outlined.Groups, stringResource(R.string.collections_tab_shared), null, onGroupsClick),
        MoreEntry(Icons.Outlined.Description, stringResource(R.string.collections_shortcut_documents), null, onDocumentsClick),
        MoreEntry(Icons.Outlined.ContentCopy, stringResource(R.string.duplicates_title), null, onDuplicatesClick),
        gifs?.let { MoreEntry(Icons.Outlined.Gif, gifsName, it.count) { onSmartAlbumClick(it.key, gifsName) } },
        MoreEntry(Icons.Outlined.PhoneAndroid, stringResource(R.string.collections_shortcut_on_phone), null, onDeviceFoldersClick),
        MoreEntry(Icons.Outlined.Delete, stringResource(R.string.trash_title), null, onTrashClick),
    )

    // Six columns: a pinned card spans three (two per row), an album two (three per row).
    LazyVerticalGrid(
        columns = GridCells.Fixed(6),
        contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(10.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
        modifier = Modifier.fillMaxSize(),
    ) {
        if (pinned.isNotEmpty()) {
            item(key = "pinned-title", span = { GridItemSpan(maxLineSpan) }) {
                SectionTitle(stringResource(R.string.albums_pinned))
            }
            items(pinned, key = { "pinned-${it.key}" }, span = { GridItemSpan(3) }) { album ->
                val kind = SmartAlbumKind.of(album.key) ?: return@items
                val name = stringResource(kind.label)
                PinnedAlbumCard(
                    name = name,
                    icon = kind.icon,
                    count = album.count,
                    coverUrl = album.coverUrl.takeIf { it.isNotBlank() }?.let(apiClient::resolveThumbnailUrl),
                    onClick = { onSmartAlbumClick(album.key, name) },
                )
            }
        }

        item(key = "mine-title", span = { GridItemSpan(maxLineSpan) }) {
            SectionTitle(stringResource(R.string.albums_mine))
        }
        if (collections.isEmpty() && albumsKnown) {
            item(key = "mine-empty", span = { GridItemSpan(maxLineSpan) }) {
                Text(
                    text = stringResource(R.string.collections_empty_message),
                    fontSize = 13.sp,
                    color = IrisTextSoft,
                    modifier = Modifier.padding(bottom = 4.dp),
                )
            }
        } else {
            items(collections, key = { "album-${it.id}" }, span = { GridItemSpan(2) }) { album ->
                AlbumTile(
                    name = album.name,
                    count = album.count,
                    coverUrl = album.coverUrl.takeIf { it.isNotBlank() }?.let(apiClient::resolveThumbnailUrl),
                    onClick = { onCollectionClick(album.id, album.name) },
                )
            }
        }

        item(key = "more-title", span = { GridItemSpan(maxLineSpan) }) {
            SectionTitle(stringResource(R.string.albums_more))
        }
        item(key = "more-list", span = { GridItemSpan(maxLineSpan) }) {
            MoreList(more)
        }
    }
}

@Composable
private fun SectionTitle(text: String) {
    Text(
        text = text,
        fontSize = 19.sp,
        fontWeight = FontWeight.Bold,
        modifier = Modifier.padding(top = 10.dp, bottom = 2.dp),
    )
}

private fun formatCount(count: Int): String = NumberFormat.getIntegerInstance(Locale.getDefault()).format(count)

@Composable
private fun Cover(url: String?, icon: ImageVector, modifier: Modifier) {
    Box(modifier = modifier.background(IrisSurfaceBright), contentAlignment = Alignment.Center) {
        if (url != null) {
            AsyncImage(
                model = url,
                contentDescription = null,
                contentScale = ContentScale.Crop,
                modifier = Modifier.fillMaxSize(),
            )
        } else {
            Icon(icon, contentDescription = null, tint = IrisTextMuted)
        }
    }
}

@Composable
private fun PinnedAlbumCard(name: String, icon: ImageVector, count: Int, coverUrl: String?, onClick: () -> Unit) {
    Row(
        modifier = Modifier
            .testTag(PINNED_ALBUMS_TAG)
            .fillMaxWidth()
            .clip(RoundedCornerShape(16.dp))
            .background(IrisSurface)
            .clickable(onClick = onClick)
            .padding(8.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Cover(coverUrl, icon, Modifier.size(52.dp).clip(RoundedCornerShape(10.dp)))
        Spacer(Modifier.width(10.dp))
        Column(modifier = Modifier.weight(1f)) {
            Text(name, fontSize = 14.sp, fontWeight = FontWeight.SemiBold, maxLines = 1, overflow = TextOverflow.Ellipsis)
            Row(verticalAlignment = Alignment.CenterVertically) {
                Icon(icon, contentDescription = null, tint = IrisTextSoft, modifier = Modifier.size(14.dp))
                Spacer(Modifier.width(4.dp))
                Text(formatCount(count), fontSize = 12.sp, color = IrisTextSoft, maxLines = 1)
            }
        }
    }
}

@Composable
private fun AlbumTile(name: String, count: Int, coverUrl: String?, onClick: () -> Unit) {
    Column(
        modifier = Modifier
            .clip(RoundedCornerShape(14.dp))
            .clickable(onClick = onClick),
    ) {
        Cover(
            coverUrl,
            Icons.Outlined.Folder,
            Modifier.fillMaxWidth().aspectRatio(1f).clip(RoundedCornerShape(14.dp)),
        )
        Text(
            name.ifBlank { "—" },
            fontSize = 13.sp,
            fontWeight = FontWeight.SemiBold,
            maxLines = 1,
            overflow = TextOverflow.Ellipsis,
            modifier = Modifier.padding(top = 6.dp),
        )
        Text(formatCount(count), fontSize = 11.5.sp, color = IrisTextSoft)
    }
}

@Composable
private fun MoreList(entries: List<MoreEntry>) {
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(16.dp))
            .background(IrisSurface),
    ) {
        entries.forEachIndexed { index, entry ->
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clickable(onClick = entry.onClick)
                    .padding(horizontal = 16.dp, vertical = 14.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Icon(entry.icon, contentDescription = null, tint = IrisTextSoft)
                Spacer(Modifier.width(14.dp))
                Text(entry.label, fontSize = 15.sp, modifier = Modifier.weight(1f))
                entry.count?.let { Text(formatCount(it), fontSize = 13.sp, color = IrisTextMuted) }
                Icon(
                    Icons.AutoMirrored.Outlined.KeyboardArrowRight,
                    contentDescription = null,
                    tint = IrisTextMuted,
                )
            }
            if (index < entries.lastIndex) HorizontalDivider(color = IrisBorder)
        }
    }
}

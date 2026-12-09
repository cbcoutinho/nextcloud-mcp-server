# Photos albums

Tools for the albums of the Nextcloud Photos app, over its WebDAV tree
(`/remote.php/dav/photos/<user>/albums`). An album references files: none of
these tools creates, moves, changes or deletes a file.

| Tool | Scope | What it does |
|------|-------|--------------|
| `nc_photos_list_albums` | `photos.read` | Your albums and those shared with you |
| `nc_photos_list_album_files` | `photos.read` | File ids, names and paths in one album |
| `nc_photos_get_file_albums` | `photos.read` | The albums a file id is in |
| `nc_photos_create_album` | `photos.write` | Create an empty album |
| `nc_photos_rename_album` | `photos.write` | Rename your own album |
| `nc_photos_delete_album` | `photos.write` | Delete your own album, keeping its files |
| `nc_photos_add_file_to_album` | `photos.write` | Add one of your files to your own album |
| `nc_photos_remove_file_from_album` | `photos.write` | Remove a file from your own album |

- Albums shared with you are read-only through these tools.
- Renaming never replaces another album: a taken name is refused.
- Deleting an album cannot be undone. It is refused when the album holds files
  the tag lists hide.
- Photos has no "albums of this file" lookup, so `nc_photos_get_file_albums`
  lists every album.
- Moving or renaming a file keeps its albums. Deleting it removes it from all
  of them, and restoring it does not add it back.
- `EXCLUDED_TAGS` and `ALLOWED_TAGS` apply. While either is set, entries for
  files someone else owns are hidden, because their path is unknown.

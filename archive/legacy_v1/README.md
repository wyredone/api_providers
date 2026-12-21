# Archived v1 manager

This is the old v1 API Provider Manager. It is no longer part of the installed
`api_providers` package; new apps use `AIClient` and `ProviderSettingsPanel`.

To open it, from the repository folder (Windows, Python with Tkinter and `requests`):

    python -m archive.legacy_v1

Moving old v1 settings into v2 does not need this folder: use **Migrate old
settings** in the v2 settings panel, or `SettingsStore().migrate_legacy()`.

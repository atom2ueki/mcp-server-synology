"""File Station tools: reads, writes, deletes.

Declarative tool catalog: description, JSON schema, handler and MCP safety
annotations live on one object, so a tool cannot ship without a classification.
"""

from tools._common import ADDITIVE, DESTRUCTIVE, READ_ONLY, ToolSpec, nas_required

TOOLS = (
    ToolSpec(
        name="list_shares",
        description="List all available shares on the Synology NAS",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
            },
            "required": [],
        },
        handler="_handle_list_shares",
        annotations=READ_ONLY,
    ),
    ToolSpec(
        name="list_directory",
        description="List contents of a directory on the Synology NAS. Returns detailed information about files and folders including name, type, size, and timestamps.",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "path": {
                    "type": "string",
                    "description": "Directory path to list (must start with /)",
                },
            },
            "required": ["path"],
        },
        handler="_handle_list_directory",
        annotations=READ_ONLY,
    ),
    ToolSpec(
        name="get_file_info",
        description="Get detailed information about a specific file or directory",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "path": {
                    "type": "string",
                    "description": "File or directory path (must start with /)",
                },
            },
            "required": ["path"],
        },
        handler="_handle_get_file_info",
        annotations=READ_ONLY,
    ),
    ToolSpec(
        name="search_files",
        description="Recursively search a directory for files and folders whose name contains the given text (case-insensitive substring match). Wildcards are not special - searching for 'report' and '*report*' return the same matches.",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "path": {
                    "type": "string",
                    "description": "Directory path to search in (must start with /)",
                },
                "pattern": {
                    "type": "string",
                    "description": "Text to look for in the name, e.g. 'invoice' or "
                    "'.pdf' (case-insensitive substring)",
                },
            },
            "required": ["path", "pattern"],
        },
        handler="_handle_search_files",
        annotations=READ_ONLY,
    ),
    ToolSpec(
        name="get_file_content",
        description="Read a file as strict UTF-8 text or lossless structured base64",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "path": {"type": "string", "description": "File path (must start with /)"},
                "encoding": {
                    "type": "string",
                    "enum": ["text", "base64"],
                    "description": "Return strict UTF-8 text (default) or structured "
                    "lossless base64",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 8388608,
                    "description": "Maximum raw bytes to read (default: 1048576; "
                    "hard maximum: 8388608)",
                },
            },
            "required": ["path"],
        },
        handler="_handle_get_file_content",
        annotations=READ_ONLY,
    ),
    ToolSpec(
        name="read_file_chunk",
        description=(
            "Read one piece of a (binary) file as base64: `length` bytes starting at "
            "`offset`. Returns total_size, next_offset/eof, chunk_sha256, the sha256 of the "
            "whole file (on the last chunk) and a file_version; a file that changes during the read is an error. Use this for "
            "DOCX/PDF/XLSX and other files too large for one get_file_content call: loop "
            "with offset=next_offset until eof, then check sha256 of the joined bytes "
            "against file_sha256. Each 16 KiB chunk costs about 15k tokens of context, so "
            "this suits files up to a few hundred KB; for larger files ask for a download "
            "link instead. Behind a gateway that compresses tool results (e.g. MCPHub), the "
            "gateway must pass base64 unchanged for chunks to arrive intact."
        ),
        schema=nas_required(
            {
                "path": {"type": "string", "description": "File path (must start with /)"},
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Byte offset to start reading at (default: 0)",
                },
                "length": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1048576,
                    "description": "Bytes to read (default: 16384; maximum: 1048576). "
                    "The last chunk may be shorter.",
                },
                "include_file_sha256": {
                    "type": "boolean",
                    "description": "Include the whole-file sha256. Default: only on the last "
                    "chunk (eof), since computing it re-reads the whole file",
                },
            },
            ["path"],
        ),
        handler="_handle_read_file_chunk",
        annotations=READ_ONLY,
    ),
    ToolSpec(
        name="chunked_upload_start",
        description=(
            "Begin a chunked upload of a (binary) file to the NAS, for files too large for "
            "one create_file call. Declare the final path, total byte count and sha256 of the "
            "whole file. Then send the pieces with chunked_upload_append (chunk_index 0, 1, "
            "2, ... in order, base64, 16 KiB recommended) and call chunked_upload_finish. "
            "Nothing is written to the NAS before finish. Every byte passes through the "
            "model's output, so this is practical for files up to a few hundred KB "
            "(hard limit 64 MiB)."
        ),
        schema=nas_required(
            {
                "path": {
                    "type": "string",
                    "description": "Full destination path on the NAS (must start with /)",
                },
                "total_size": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 67108864,
                    "description": "Exact size of the whole file in bytes",
                },
                "sha256": {
                    "type": "string",
                    "description": "Lower-case hex sha256 of the whole file",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Whether finish may overwrite an existing file (default: false)",
                },
            },
            ["path", "total_size", "sha256"],
        ),
        handler="_handle_chunked_upload_start",
        annotations=ADDITIVE,
    ),
    ToolSpec(
        name="chunked_upload_append",
        description=(
            "Append the next base64 piece to a chunked upload started with "
            "chunked_upload_start. chunk_index must be the next index in order; re-sending "
            "the last accepted chunk unchanged is a safe no-op retry. Writes only to the "
            "server's private staging file, not to the NAS."
        ),
        schema={
            "type": "object",
            "properties": {
                "upload_id": {"type": "string", "description": "upload_id from chunked_upload_start"},
                "chunk_index": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "0-based index of this chunk",
                },
                "content": {
                    "type": "string",
                    "description": "Strict base64 of the chunk (at most 1048576 decoded bytes)",
                },
                "chunk_sha256": {
                    "type": "string",
                    "description": "Optional sha256 of the decoded chunk, checked on arrival",
                },
            },
            "required": ["upload_id", "chunk_index", "content"],
        },
        handler="_handle_chunked_upload_append",
        annotations=ADDITIVE,
    ),
    ToolSpec(
        name="chunked_upload_finish",
        description=(
            "Finish a chunked upload: check that the received bytes match the declared size "
            "and sha256, upload the file to the NAS in one piece, then confirm the size on "
            "the NAS and (by default) re-read it to confirm the sha256. `path` and "
            "`overwrite` must repeat the values given to chunked_upload_start. Calling "
            "finish again for an upload that already finished returns the same result."
        ),
        schema=nas_required(
            {
                "upload_id": {"type": "string", "description": "upload_id from chunked_upload_start"},
                "path": {
                    "type": "string",
                    "description": "Destination path, identical to the one given at start",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Must match the value given at start (default: false); "
                    "true replaces an existing file",
                },
                "verify_remote_sha256": {
                    "type": "boolean",
                    "description": "Re-download the uploaded file and compare sha256 (default: true)",
                },
            },
            ["upload_id", "path"],
        ),
        handler="_handle_chunked_upload_finish",
        annotations=ADDITIVE,
    ),
    ToolSpec(
        name="chunked_upload_abort",
        description="Abort a chunked upload and discard its staged data (nothing on the NAS changes)",
        schema={
            "type": "object",
            "properties": {
                "upload_id": {"type": "string", "description": "upload_id from chunked_upload_start"},
            },
            "required": ["upload_id"],
        },
        handler="_handle_chunked_upload_abort",
        annotations=ADDITIVE,
    ),
    ToolSpec(
        name="create_download_link",
        description=(
            "Create a temporary public download link for one file (FileStation "
            "Sharing), for files too large to move through tool calls. Anyone holding the "
            "link can download the file until it is revoked: the server revokes it after "
            "ttl_minutes (default 15); DSM's own expiry date (the day after the TTL ends, "
            "so up to ~48 h) is the backstop if the server restarts first. Refused if the "
            "file already has a sharing link, so links made by people are never touched. "
            "The URL scheme (https or http) is whatever DSM is configured to generate. "
            "Only available when the operator sets MCP_ENABLE_DOWNLOAD_LINKS=true."
        ),
        schema=nas_required(
            {
                "path": {"type": "string", "description": "File path (must start with /)"},
                "ttl_minutes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1440,
                    "description": "Minutes until the server revokes the link (default: 15)",
                },
            },
            ["path"],
        ),
        handler="_handle_create_download_link",
        annotations=DESTRUCTIVE,
    ),
    ToolSpec(
        name="revoke_download_link",
        description="Revoke a download link that create_download_link made in this server process (other sharing links are refused; the file stays untouched)",
        schema=nas_required(
            {"link_id": {"type": "string", "description": "id returned by create_download_link"}},
            ["link_id"],
        ),
        handler="_handle_revoke_download_link",
        annotations=ADDITIVE,
    ),
    ToolSpec(
        name="rename_file",
        description="Rename a file or directory on the Synology NAS",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "path": {
                    "type": "string",
                    "description": "Full path to the file/directory to rename (must start with /)",
                },
                "new_name": {
                    "type": "string",
                    "description": "New name for the file/directory (just the name, not full path)",
                },
            },
            "required": ["path", "new_name"],
        },
        handler="_handle_rename_file",
        annotations=DESTRUCTIVE,
    ),
    ToolSpec(
        name="move_file",
        description="Move a file or directory to a new location on the Synology NAS",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "source_path": {
                    "type": "string",
                    "description": "Full path to the file/directory to move (must start with /)",
                },
                "destination_path": {
                    "type": "string",
                    "description": "Where to move it (must start with /): an "
                    "existing directory to move into, or a "
                    "full path whose last segment is the new "
                    "name",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Whether to overwrite existing files at "
                    "destination (default: false)",
                },
            },
            "required": ["source_path", "destination_path"],
        },
        handler="_handle_move_file",
        annotations=DESTRUCTIVE,
    ),
    ToolSpec(
        name="copy_file",
        description="Copy one regular file server-side into an existing NAS directory and verify target path and byte count; not a transactionally consistent backup of a live database",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "source_path": {
                    "type": "string",
                    "description": "Full path to the regular file to copy (must start with /)",
                },
                "destination_folder": {
                    "type": "string",
                    "description": "Existing destination directory (must "
                    "start with /); the filename is "
                    "preserved",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Whether to overwrite an existing same-named file "
                    "(default: false)",
                },
            },
            "required": ["source_path", "destination_folder"],
        },
        handler="_handle_copy_file",
        annotations=DESTRUCTIVE,
    ),
    ToolSpec(
        name="create_file",
        description="Create a UTF-8 text or lossless base64-encoded file on the Synology NAS",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "path": {
                    "type": "string",
                    "description": "Full path where the file should be created (must start with /)",
                },
                "content": {
                    "type": "string",
                    "description": "Text or strict base64 content (default: empty string)",
                },
                "encoding": {
                    "type": "string",
                    "enum": ["text", "base64"],
                    "description": "Interpret content as UTF-8 text (default) or "
                    "strict base64; decoded content is limited to "
                    "8388608 bytes",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Whether to overwrite existing file (default: false)",
                },
            },
            "required": ["path"],
        },
        handler="_handle_create_file",
        annotations=DESTRUCTIVE,
    ),
    ToolSpec(
        name="create_directory",
        description="Create a new directory on the Synology NAS",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "folder_path": {
                    "type": "string",
                    "description": "Parent directory path where the new folder "
                    "should be created (must start with /)",
                },
                "name": {"type": "string", "description": "Name of the new directory to create"},
                "force_parent": {
                    "type": "boolean",
                    "description": "Whether to create parent directories if they "
                    "don't exist (default: false)",
                },
            },
            "required": ["folder_path", "name"],
        },
        handler="_handle_create_directory",
        annotations=ADDITIVE,
    ),
    ToolSpec(
        name="delete",
        description="Delete a file or directory on the Synology NAS (auto-detects type)",
        schema={
            "type": "object",
            "properties": {
                "nas_name": {
                    "type": "string",
                    "description": "NAS identifier from settings.json (e.g. 'nas1', 'nas2')",
                },
                "base_url": {
                    "type": "string",
                    "description": "Synology NAS base URL (alternative to nas_name)",
                },
                "path": {
                    "type": "string",
                    "description": "Full path to the file/directory to delete (must start with /)",
                },
            },
            "required": ["path"],
        },
        handler="_handle_delete",
        annotations=DESTRUCTIVE,
    ),
)

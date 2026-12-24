"""Task Scheduler: user-defined scripts, scheduled or run at boot-up/shutdown.

Declarative tool catalog: description, JSON schema, handler and MCP safety
annotations live on one object, so a tool cannot ship without a classification.
"""

from tools._common import DESTRUCTIVE, READ_ONLY, ToolSpec, nas_props, nas_required

TOOLS = (
    ToolSpec(
        name="synology_task_list",
        description="Read-only. Task Scheduler tasks: name, id, kind (triggered at bootup/shutdown, or scheduled), owner, enabled, the script, schedule, last run and exit status, plus whether DSM is saving task output.",
        schema=nas_props(
            {
                "name": {
                    "type": "string",
                    "description": "Only the task with this exact name. Omit for all.",
                },
            },
        ),
        handler="_handle_task_list",
        annotations=READ_ONLY,
    ),
    ToolSpec(
        name="synology_task_set",
        description="Create, or update by name, a user-defined script task: triggered at bootup/shutdown or on a schedule, owned by root (default) or another user. A root task re-confirms the logged-in account's password, as DSM's UI does. Requires confirm=true. Returns before/after read back.",
        schema=nas_required(
            {
                "name": {
                    "type": "string",
                    "description": "Task name; an existing task with this name is updated.",
                },
                "script": {
                    "type": "string",
                    "description": "Shell commands to run (max 8192 characters).",
                },
                "trigger": {
                    "type": "string",
                    "enum": ["bootup", "shutdown", "schedule"],
                    "description": "bootup/shutdown for a triggered task, schedule for a scheduled one. DSM cannot change a task between these in place.",
                },
                "owner": {
                    "type": "string",
                    "description": "DSM user the script runs as. Default root.",
                },
                "enable": {
                    "type": "boolean",
                    "description": "Enabled. Default true.",
                },
                "schedule": {
                    "type": "object",
                    "description": "For trigger=schedule: {repeat: daily|weekly|once, week_days: [0=Sun..6] (daily/weekly, default all), date: 'YYYY/M/D' (once), hour: 0-23, minute: 0-59}.",
                    "properties": {
                        "repeat": {
                            "type": "string",
                            "enum": ["daily", "weekly", "once"],
                        },
                        "week_days": {
                            "type": "array",
                            "items": {
                                "type": "integer",
                            },
                        },
                        "date": {
                            "type": "string",
                        },
                        "hour": {
                            "type": "integer",
                        },
                        "minute": {
                            "type": "integer",
                        },
                    },
                },
                "notify_mail": {
                    "type": "string",
                    "description": "Email DSM notifies after each run. Omit for no notification.",
                },
                "notify_only_on_error": {
                    "type": "boolean",
                    "description": "With notify_mail, only notify when the script exits non-zero.",
                },
                "id": {
                    "type": "integer",
                    "description": "Task id, only needed when several tasks share the name.",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "Must be true.",
                },
            },
            ["name", "script", "trigger", "confirm"],
        ),
        handler="_handle_task_set",
        annotations=DESTRUCTIVE,
    ),
    ToolSpec(
        name="synology_task_run",
        description="Run a Task Scheduler task now. With wait_seconds, poll for up to that long (max 300) and return the exit status and output of the newest run to finish since the call. DSM gives a run no id to match, so if the same task also runs from its schedule or another caller meanwhile, that run may be the one returned. Requires confirm=true.",
        schema=nas_required(
            {
                "name": {
                    "type": "string",
                    "description": "Task name.",
                },
                "id": {
                    "type": "integer",
                    "description": "Task id, only needed when several tasks share the name.",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "Seconds to wait for the run to finish. Default 0 (return once started). One last check is made when the time is up, so the call can take longer by the time DSM needs to answer it.",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "Must be true. The script really runs, as its owner.",
                },
            },
            ["name", "confirm"],
        ),
        handler="_handle_task_run",
        annotations=DESTRUCTIVE,
    ),
    ToolSpec(
        name="synology_task_result",
        description="Read-only. A task's latest run (or result_id): trigger, start/stop time, exit code, and its script output when DSM's 'Save output results' was on for that run.",
        schema=nas_required(
            {
                "name": {
                    "type": "string",
                    "description": "Task name.",
                },
                "id": {
                    "type": "integer",
                    "description": "Task id, only needed when several tasks share the name.",
                },
                "result_id": {
                    "type": "integer",
                    "description": "A specific run, as a previous result reported it. Default: the latest.",
                },
            },
            ["name"],
        ),
        handler="_handle_task_result",
        annotations=READ_ONLY,
    ),
    ToolSpec(
        name="synology_task_delete",
        description="Delete a Task Scheduler task. Refused while another triggered task depends on it. Requires confirm=true. Returns what was deleted.",
        schema=nas_required(
            {
                "name": {
                    "type": "string",
                    "description": "Task name.",
                },
                "id": {
                    "type": "integer",
                    "description": "Task id, only needed when several tasks share the name.",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "Must be true.",
                },
            },
            ["name", "confirm"],
        ),
        handler="_handle_task_delete",
        annotations=DESTRUCTIVE,
    ),
    ToolSpec(
        name="synology_task_output_set",
        description="Turn Task Scheduler's 'Save output results' on or off. Only runs made while it is on have output to read. Requires confirm=true. Returns before/after.",
        schema=nas_required(
            {
                "enable": {
                    "type": "boolean",
                    "description": "Save task output (true) or not (false).",
                },
                "output_path": {
                    "type": "string",
                    "description": "Shared-folder path to save it under, e.g. 'docker/task-logs'. Required when enabling with none set. When omitted, the path read just before the change is sent back, which would undo a path change made elsewhere at that moment.",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "Must be true.",
                },
            },
            ["enable", "confirm"],
        ),
        handler="_handle_task_output_set",
        annotations=DESTRUCTIVE,
    ),
)

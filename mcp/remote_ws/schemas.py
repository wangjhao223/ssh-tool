"""Pure-data MCP tool schemas with zero runtime imports for fast stdio cold start."""

S = {"type": "string"}
INTEGER = {"type": "integer"}
BOOLEAN = {"type": "boolean"}
SERVER_ARG = S
CWD_ARG = S
ENV_ARG = S
GPU_ARG = S
VERBOSE_ARG = BOOLEAN

DOWNLOAD_STATES = ["cancelled", "completed", "interrupted", "running", "starting"]
GUIDE_TOPICS = [
    "connection",
    "downloads",
    "environment",
    "files",
    "jobs",
    "maintenance",
    "shell",
    "troubleshooting",
    "uploads",
]


def tool_schema(properties, required):
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def compact_schema(schema):
    value = {
        key: item
        for key, item in schema.items()
        if key in {"type", "enum", "required", "additionalProperties"}
    }
    if schema.get("type") == "object":
        value["properties"] = {
            key: compact_schema(item) for key, item in schema["properties"].items()
        }
        value["additionalProperties"] = False
    elif schema.get("type") == "array":
        value["items"] = compact_schema(schema["items"])
    return value


CORE_TOOL_SPECS = [
    (
        "connection_query",
        "status 查本地连接状态；diagnose 无弹窗探测网络/认证故障。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["status", "diagnose"]},
                server=S,
                all=BOOLEAN,
                verbose=VERBOSE_ARG,
                timeout_sec=INTEGER,
            ),
            ["action"],
        ),
    ),
    (
        "exec",
        "远端短 Bash（长任务用 job_control）；越界写须获准后同参 confirmed=true。",
        tool_schema(
            dict(
                command=S,
                server=S,
                cwd=S,
                conda_env=S,
                gpus=S,
                timeout_sec=INTEGER,
                max_output_chars=INTEGER,
                confirmed=BOOLEAN,
            ),
            ["command"],
        ),
    ),
    (
        "job_query",
        "list 列项目任务；tail 游标续读日志（须 job）。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["list", "tail"]},
                server=S,
                project=S,
                limit=INTEGER,
                verbose=VERBOSE_ARG,
                job=S,
                lines=INTEGER,
                cursor=S,
                max_chars=INTEGER,
                query=S,
                errors=BOOLEAN,
                context_lines=INTEGER,
            ),
            ["action"],
        ),
    ),
    (
        "job_control",
        "start 启后台任务（须 command/name）；stop 核实身份后停止（须 job）。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["start", "stop"]},
                server=S,
                project=S,
                command=S,
                name=S,
                cwd=S,
                conda_env=S,
                gpus=S,
                confirmed=BOOLEAN,
                job=S,
                force=BOOLEAN,
            ),
            ["action"],
        ),
    ),
    (
        "resource_query",
        "gpus 查空闲卡；conda 列环境（details=true 查版本，指定 name 测 CUDA）。",
        tool_schema(
            dict(
                resource={"type": "string", "enum": ["gpus", "conda"]},
                server=S,
                name=S,
                details=BOOLEAN,
            ),
            ["resource"],
        ),
    ),
]

LINE_RANGES = {
    "type": "array",
    "items": tool_schema(
        dict(start_line=INTEGER, max_lines=INTEGER),
        ["start_line", "max_lines"],
    ),
}

FILE_TOOL_SPECS = [
    (
        "file_query",
        "list 列目录；read 读行段；search 字面搜（query/queries，可 files_only）；project 索引/批读；outline 代码骨架。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["list", "read", "search", "project", "outline"]},
                path=S,
                server=S,
                offset=INTEGER,
                limit=INTEGER,
                start_line=INTEGER,
                max_lines=INTEGER,
                ranges=LINE_RANGES,
                max_chars=INTEGER,
                compact=BOOLEAN,
                query=S,
                queries={"type": "array", "items": S},
                file_glob=S,
                context_lines=INTEGER,
                case_sensitive=BOOLEAN,
                include_sha256=BOOLEAN,
                files_only=BOOLEAN,
                files={
                    "type": "array",
                    "items": tool_schema(
                        dict(path=S, start_line=INTEGER, max_lines=INTEGER, ranges=LINE_RANGES),
                        ["path"],
                    ),
                },
                depth=INTEGER,
            ),
            ["action", "path"],
        ),
    ),
    (
        "workspace_write",
        "edit 按 SHA-256 原子替换；create 原子新建（不覆盖）；init 建项目目录。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["edit", "create", "init"]},
                path=S,
                server=S,
                expected_sha256=S,
                edits={
                    "type": "array",
                    "items": tool_schema(
                        dict(old_text=S, new_text=S),
                        ["old_text", "new_text"],
                    ),
                },
                include_diff=BOOLEAN,
                max_chars=INTEGER,
                content=S,
                create_parents=BOOLEAN,
                executable=BOOLEAN,
                project=S,
            ),
            ["action"],
        ),
    ),
    (
        "download_query",
        "list 查下载池；status 查进度（须 task_id，仅 completed 完成）。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["list", "status"]},
                state={"type": "string", "enum": DOWNLOAD_STATES},
                offset=INTEGER,
                limit=INTEGER,
                task_id=S,
                wait_sec=INTEGER,
                verbose=BOOLEAN,
                verify_local=BOOLEAN,
            ),
            ["action"],
        ),
    ),
    (
        "download_control",
        "start 启后台下载（须 remote_path）；cancel/resume 控完整 task_id。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["start", "cancel", "resume"]},
                remote_path=S,
                server=S,
                local_path=S,
                task_id=S,
            ),
            ["action"],
        ),
    ),
]

UPLOAD_TOOL_SPECS = [
    (
        "upload_query",
        "list 查上传池；status 查进度（须 task_id，仅 completed 完成）。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["list", "status"]},
                state={"type": "string", "enum": DOWNLOAD_STATES},
                offset=INTEGER,
                limit=INTEGER,
                task_id=S,
                wait_sec=INTEGER,
                verbose=BOOLEAN,
            ),
            ["action"],
        ),
    ),
    (
        "upload_control",
        "start 启后台上传（须 local_path/remote_path）；cancel/resume 控完整 task_id。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["start", "cancel", "resume"]},
                local_path=S,
                remote_path=S,
                server=S,
                create_parents=BOOLEAN,
                executable=BOOLEAN,
                task_id=S,
            ),
            ["action"],
        ),
    ),
]

SHELL_TOOL_SPECS = [
    (
        "shell_query",
        "list 列交互会话；read 按游标读取输出（须 session_id，可 wait_ms/expect）。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["list", "read"]},
                server=S,
                session_id=S,
                cursor=INTEGER,
                max_chars=INTEGER,
                tail=BOOLEAN,
                raw=BOOLEAN,
                wait_ms=INTEGER,
                idle_ms=INTEGER,
                expect=S,
            ),
            ["action"],
        ),
    ),
    (
        "shell_control",
        "open 开远端 PTY；write 发文本/按键并等输出；resize 改尺寸；close 关闭单会话。",
        tool_schema(
            dict(
                action={"type": "string", "enum": ["open", "write", "resize", "close"]},
                server=S,
                command=S,
                cwd=S,
                conda_env=S,
                gpus=S,
                cols=INTEGER,
                rows=INTEGER,
                session_id=S,
                text=S,
                keys={"type": "array", "items": S},
                raw=BOOLEAN,
                wait_ms=INTEGER,
                idle_ms=INTEGER,
                expect=S,
                max_chars=INTEGER,
                confirmed=BOOLEAN,
            ),
            ["action"],
        ),
    ),
]

GUIDE_TOOL_SPECS = [
    (
        "get_guide",
        "只读本地指南（无网络）；workspace 查配置，environment 查环境（verbose 展开）。",
        {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "enum": ["index", "workspace"] + GUIDE_TOPICS,
                    "default": "index",
                },
                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                "max_lines": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 80,
                },
                "server": {
                    "type": "string",
                    "description": "仅 workspace/environment；省略时解析当前项目默认服务器",
                },
                "verbose": {
                    "type": "boolean",
                    "default": False,
                    "description": "仅 workspace/environment；workspace 增加服务器清单/维护路径，environment 读取并拼接所选说明正文及路径",
                },
            },
            "additionalProperties": False,
        },
    ),
]

ALL_TOOL_SPECS = [
    (name, description, compact_schema(schema))
    for name, description, schema in (
        CORE_TOOL_SPECS + FILE_TOOL_SPECS + UPLOAD_TOOL_SPECS + SHELL_TOOL_SPECS + GUIDE_TOOL_SPECS
    )
]

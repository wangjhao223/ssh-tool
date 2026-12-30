# 文件与编辑

## 先完成当前任务

- 定位：`file_query(action='search', path='demo', query='batch_size')` 或多关键词 `queries=['batch_size','lr']`（1–6 项，单遍扫描去重）。字面搜索，不解释 Shell/正则；可用 `file_glob='*.py'` 缩小范围。
- 骨架：`file_query(action='outline', path='demo/train.py')`；提取类/函数/标题/顶层键及行号，定位后再用 `read(ranges=[...])` 定点读。
- 阅读：`file_query(action='read', path='demo/config.py')`；按返回的 `next_line` 续读，用 `start_line`/`max_lines`/`max_chars` 显式扩大。
- 相关依赖：`file_query(action='project', path='demo', files=[{'path':'config.py'},{'path':'train.py','ranges':[{'start_line':1,'max_lines':40}]}])`，批量读选定文件或片段。
- 编辑：`workspace_write(action='edit', path='demo/config.py', expected_sha256='<读取的SHA-256>', edits=[{'old_text':'batch_size = 16','new_text':'batch_size = 32'}])`。
- 新建：`workspace_write(action='create', path='demo/run.sh', content='#!/usr/bin/env bash\n...', create_parents=true, executable=true)`；原子创建新 UTF-8 文件，目标已存在时拒绝覆盖，返回新文件 `sha256` 可直接衔接编辑。
- 初始化：`workspace_write(action='init', project='demo')`；创建代码目录及数据目录下的 data/checkpoints/results/logs，已有目录不改。

局部任务只读目标、相关调用/导入、依赖声明、必要配置和覆盖该行为的测试；不要求先通读全项目或耗尽整个索引。需要结构时用 project 的索引或 list；根据证据逐步补读关联模块。全项目审查才沿入口和数据流扩大覆盖，维护已读/待续读范围，不把搜索片段当作完整模块理解。

## 读取与显式展开

本节的 list/read/search/project/outline 均指 `file_query` 的 action，edit/create/init 指 `workspace_write` 的 action，不是独立工具。

list 不递归，默认 25 项、`compact=true` 返回紧凑 `index` 行（`dir`/`file`/`link`/`restricted`/`other`），`limit`/`offset` 分页；`compact=false` 恢复完整 `entries` 对象数组。read 默认 100 行/3000 字符、紧凑 blocks，`compact=false` 可恢复逐行数组；版本为 size/mtime_ns，可编辑文本返回整文件 SHA-256。单段用顶层 next_line；多段 `ranges=[{'start_line':10,'max_lines':20}, ...]` 必须递增且不重叠，总计最多 2000 行，不与外层 start_line/max_lines 或 compact=false 混用，未读完按各 block.next_line 续读。不要为确认短 diff 反复读整文件。

outline 提取单个 UTF-8 文本文件（上限 4 MiB）的代码/结构骨架：Python 使用 AST（保留装饰器与签名，语法错自动退回轻量正则），并支持 Markdown/Shell/YAML/TOML/JSON/JS/TS/Go/Rust/C/C++/Java 及通用回退。默认 `max_chars=2500`（最大 20000）、`include_sha256=false`；超预算截断时返回 `truncated=true` 与 `total_symbols`，`include_sha256=true` 附带整文件 SHA-256 便于直接衔接编辑。

project 省略 files 返回紧凑索引，默认 depth=2、limit=60、max_chars=4000，按 next_offset 分页；不跟随符号链接，排除 .git/缓存/环境/.jobs，不进入非当前用户目录。`depth` 可显式增加。`incomplete`、`depth_limited`、`restricted`、`reason` 表示覆盖受限，缩小范围或继续分页；局部任务不必遍历无关目录。索引是实时视图，目录变化会影响分页。

project 的 files 一次 1–8 个项目内相对文件行段，每项可传传统 `start_line`/`max_lines`（默认从第 1 行读最多 120 行）或 `ranges`（每文件 1–4 段递增不重叠的 `{start_line,max_lines}`，单文件总计最多 2000 行，不与项内 `start_line`/`max_lines` 混用），共享 max_chars 预算；files 不与 depth/offset/limit 混用。`pending` 给出未读/未读完文件及可直接重放的续读位置（多段项保留 `ranges`）。`complete` 只表示本批文件从指定起点读到末尾，不表示读过起点前或全项目。文件独立读取，不是项目快照；版本变化需重读受影响文件。批量读取的符号链接目标也须在项目真实目录内。

search 接受 `query` 或 `queries`（二选一互斥；`queries` 含 1–6 个 1–256 字符单行字面关键词，单遍扫描合并重叠上下文行并去重，命中文件额外返回排序后的 `matched_queries`）。默认 limit=8、context_lines=0、max_chars=1800，有界返回，可显式扩大；`files_only=true` 仅返回命中文件路径与行号列表（多关键词时含 `matched_queries`，不回传正文块，大仓库定位最省 token）；`include_sha256=true` 为可编辑大小文件增加版本核对。只扫描自有普通 UTF-8 文件，不跟随子符号链接；默认排除 .git/__pycache__/.venv/venv/.jobs/data/datasets/checkpoints/weights，明确指定内部文件可读取。扫描受单文件 8 MiB、累计 32 MiB、5000 目录项和 5 秒限制。`incomplete` 或输出受限不能当作全目录无匹配；用 match_lines 补读、缩小范围。二进制/排除项计入 skipped（仅保留非零项）；搜索期间文件变化报错。大日志优先 job_query 的 tail 分支或下载。

## 安全与编辑

相对路径基于所选服务器 CODE_ROOT，支持 ~/；真实路径及符号链接目标仅限 CODE_ROOT、DATA_ROOT、/tmp、/var/tmp、/dev/shm，临时对象须属当前用户。project 不扩大 roots，不读其他用户目录；文件专用工具没有 confirmed 绕过。

read/edit 文本须为 UTF-8；可编辑文件与结果均不超过 4 MiB，较大文件只分段读，二进制/超长行可下载。下载默认使用所有项目共享的 default 池，无需配置 TASK；同池可并行，但目标不覆盖，详见 downloads。read 期间变化报错，响应受总预算限制。

edit 只改当前用户拥有的现有普通文件，不创建文件、不改多硬链接。expected_sha256 必须匹配整文件；edits 1–100 项顺序应用，每项 old_text 非空且在当时文本中唯一匹配。全部成功并再次核对版本才同目录原子替换，保留属主/组/权限和 LF/CRLF，失败不改原文件。默认 include_diff=false；`include_diff=true` 显式查短 diff，`max_chars` 调整差异预算（默认 1000）。短 diff 仅有界预览，不能替代语法/运行验证。

create 仅在授权 roots 内以 `O_CREAT|O_EXCL|O_NOFOLLOW` 原子新建 UTF-8 文本文件（上限 4 MiB、无空字节），不覆盖已有文件或符号链接；`create_parents=true` 才在授权 roots 内逐级安全建父目录，`executable=true` 设 0755（默认 0644）。

版本校验不是任意编辑器间的通用 CAS。超时、断线或替换/新建后报错可能已经写入，先重读核对，不自动重写。file_query 的 action/path 必填，search 还需且仅需 query 或 queries 之一；workspace_write 的 action 必填，edit 需 path/expected_sha256/edits，create 需 path/content，init 需 project。完整参数矩阵与内部协议见 maintenance。

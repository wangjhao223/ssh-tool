# 命令、后台任务和 GPU

## 选择执行方式

GPU 前 `resource_query(resource='gpus')` 查显存/利用率/占用者，选空闲卡；检查不是预留。环境列表用 `resource_query(resource='conda', details=false)`，需要 Python/torch 版本摘要时显式 `details=true`（全量采用轻量 metadata 探测，需实测 CUDA 时再加 `name='<已有环境>'`）；缺依赖报告，不安装。conda_env 选择已有环境，省略不激活，不手动 activate。

短命令用 `exec(command='<Bash>', cwd='demo', conda_env='<已有环境>')`；预计超过 30–60 秒或可能触及客户端调用超时的命令直接改用 `job_control(action='start')`。cwd 默认 CODE_ROOT，相对路径基于 CODE_ROOT，支持绝对/~/路径。gpus 为逗号编号，设置 CUDA_VISIBLE_DEVICES。输出默认 2000 字符，`max_output_chars`（上限 30000）/`timeout_sec` 显式调整；stdout/stderr 持续读取，只保留有界头尾并标省略，超量不停止命令或偷偷落盘。需要全文时主动将日志写到获授权的数据目录，再分段读取或下载。

用户级 MCP 的 env 在所有业务项目间固定共享，不随当前目录自动切换；不要求业务项目配置 MCP，也不默认设置 REMOTE_WS_PROJECT。长任务优先显式传 project；下载 TASK 与远程 project 是不同范围，默认所有项目共享 default 下载池，显式 TASK 只用于特殊下载隔离，不改变任务日志或远程 roots。

长任务用 `job_control(action='start', project='demo', name='train', command='python train.py', conda_env='<已有环境>')`。project 显式传入或来自 REMOTE_WS_PROJECT，均缺失则执行前拒绝。name/project 只允许字母数字_.-。日志在 DATA_ROOT/<project>/logs，返回任务 ID、PID、状态和唯一日志路径，不部署服务器辅助脚本。

exec/start 的越界写启发式拦截不代替授权；脚本运行期写出同样受限。先说明并获明确同意，才同参加 confirmed=true；不自动确认，不因命令放行安装组件。超时/断线或部分执行先查实际状态，禁止自动再启动。

## 查询、续读与停止

```text
job_query {"action":"list","project":"demo"}
job_query {"action":"tail","project":"demo","job":"<任务ID>"}
job_query {"action":"tail","project":"demo","job":"<任务ID>","errors":true}
job_control {"action":"stop","project":"demo","job":"<任务ID>"}
```

list 按 project（显式值或 REMOTE_WS_PROJECT）限定日志，均缺失才查看全部项目及公共旧日志；默认 5 项摘要，`limit`/`verbose=true` 显式扩展数量/元数据。

tail 默认末尾 10 行/2000 字符，返回 text/cursor/more，`lines`/`max_chars` 显式调整；后续携 cursor 只读新增，more=true 按游标继续，无变化不重复旧日志。活跃任务未写完末行等待换行，pending_line=true；完成后可读无换行尾行，超长行不静默跳过。job 支持完整 ID、12 位前缀、名称、PID、日志名或路径；完整/短 ID 可定向定位历史任务，不受最近名称查找窗口限制。project 限定范围，跨项目路径拒绝；前缀歧义用完整 ID。

过滤用 query（不区分大小写字面关键词）或 errors=true，二选一；context_lines 调整上下文。返回命中上下文及完整 Python Traceback，普通日志也推进游标。初次/后续扫描窗口有界（约 1 MiB/2000 行/5 秒），空结果不代表全部历史无错误；lines 限返回块数。异常未写完时 pending_exception=true，已结束但原文缺尾为 exception_incomplete=true；整块超预算报错，不静默删调用栈，可增预算、分段读或下载。

游标绑定服务器、真实日志、文件身份/偏移及过滤条件；切换过滤、日志或服务器，替换/缩短文件、旧格式游标失效时省略 cursor 重读。分页边缘上下文可能重叠。

stop 重新核对日志及实际身份，以 pidfd 只停已核验的同属主/组/会话成员；默认 SIGTERM，force=true 为 SIGKILL，不回退到猜测 PID/killpg。同名/同 PID/重复 ID 多候选拒绝，改完整 ID 或唯一日志路径；旧日志身份不足也拒绝。缺 pidfd 支持报告，不安装。停止期间新派生进程不追杀；部分停止/超时先查任务，不自动再次发送。

所有分支选择器显式必填，tail/stop 的 job 必填，未知/跨分支参数拒绝。完整参数矩阵、任务头/游标兼容及内部职责见 maintenance。

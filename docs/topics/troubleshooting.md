# 故障处理

先分清参数、配置、连接和命令错误；状态不确定先核查，不自动重试有副作用的操作。

- 工具不出现：检查用户级 MCP/插件的启用状态与入口路径，必要时新建对话或重载客户端；业务项目不要求单独配置 MCP。0.21.0 公开 10 个带标准只读/写 annotations 的工具，支持客户端按需配置 eager/lazy；导航见 get_guide()，旧公开工具名不是隐藏别名。默认不设置 REMOTE_WS_TASK，所有项目共享 default 下载池，显式 TASK 只用于特殊隔离。
- 参数被拒：action/resource 显式必填，未知值/参数、缺必需字段及跨分支参数（即使 false/null）均拒绝；先修正，不原样重试。完整矩阵见 maintenance。
- 摘要太短/内容不全：默认有界输出，显式增 limit/lines/max_lines/max_chars/max_output_chars，或用 verbose/next_line/next_offset/pending/cursor 继续；仅沿当前任务相关依赖补读。environment 默认摘要不加载单机说明正文；需要时用 `get_guide(topic='environment', verbose=true)` 展开所选服务器正文及来源详情，按 next_line 续读时保持 verbose=true。incomplete/空搜索/空过滤结果不等于全目录或全历史没有内容。
- configured=false：名录不等于已配置，不是网络/密码错误。workspace 不补 roots/Conda；不要直接执行，由用户授权补齐该机独立配置。当前环境摘要见 environment，权限/版本历史见 maintenance，不改真实配置来“试一下”。
- 配置报错：当前 v3 要求 remote-ws.conf 仅含 FORMAT_VERSION/可选 DEFAULT_SERVER，所选 servers.d/<名称>.conf 完整提供 CODE_ROOT/DATA_ROOT/CONDA_ROOT/CONDA_INIT，不共享或继承 roots/Conda。格式/权限/路径不安全仍报错，不能当未配置绕过；不自动迁移、混用或降级版本，不从旧备份恢复共享配置，详见 maintenance。
- 网络/端口异常或已有 socket 仍失败：connection_query(action='diagnose')；查网络/VPN/地址/端口，不捕获窗口判断密码，不自动关闭共享 master。
- 登录超时/无法弹窗：完成现有窗口，或把工具返回的 `bash <工具目录>/scripts/connect.sh <服务器名>` 原样交给用户；只有确认原操作未执行才重试。保活通知只是提醒，不代替登录。
- 命令非零退出：读输出，不把普通命令错误当 SSH 故障。缺环境、命令或依赖报告，不安装。
- 超时/断线/部分执行报错：可能已经执行，先查任务、日志或文件；不自动重跑、重写或重复停止。主机密钥变化先核实，不删 known_hosts。
- 编辑冲突：file_query 的 read 重读并核对，再组织 workspace_write 的 edit；替换超时先确认是否已写。短 diff 不是功能验证。exec/start 越界先获明确同意再同参加 confirmed=true；文件工具不绕过。
- 下载 interrupted：在原下载池（默认不设置 TASK 的 default，特殊隔离时使用原 REMOTE_WS_TASK）用 download_query(action='status', task_id='<完整下载ID>', verbose=true) 查阶段/原因，核对归属后在网络恢复时用 download_control(action='resume', task_id='<完整下载ID>') 手动续传。源变/前缀损坏不清空、不覆盖，保存的服务器/roots 快照不随当前配置改变，completed 才完成。
- 下载 busy：锁按下载 UUID 而非 TASK，先查该完整 ID 的状态，不能据此判断同池其他下载被阻塞；取消/续传不接受前缀。同池可并行，但目标不覆盖；需要下载同一来源时显式选择不同 local_path。
- tail 游标失效：省略 cursor 重读；换过滤条件也重置。任务前缀歧义/同名多候选用完整 ID 或唯一日志路径并指定 project；旧日志身份不足不能凭 PID 绕过安全停止。

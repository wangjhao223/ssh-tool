# 当前服务器环境操作

先用 `get_guide(topic='workspace')` 确认当前服务器、configured 状态与实际 roots。用户级 MCP 全局可见，不要求业务项目配置；上下文不随业务目录自动切换，默认不设 REMOTE_WS_TASK，下载记录/目录在所有项目间共享 default 池，同 TASK 可并行。服务器选择为显式 server > REMOTE_WS_SERVER > DEFAULT_SERVER；无效值报错，不静默回退。此主题默认服务当前选中服务器，不要求阅读其他服务器或历史记录。

- 查已有环境：`resource_query(resource='conda', details=false)`；只列环境。需要 Python/torch 摘要时显式 `details=true`（全量用轻量 metadata 探测，传 `name='<已有环境>'` 才实测 `torch.cuda.is_available()`），不存在报错。
- 执行：`exec(command='python ...', conda_env='<已有环境>')`；长任务用 `job_control(action='start', project='<项目>', name='<任务名>', command='python ...', conda_env='<已有环境>')`。
- conda_env 省略不激活 Conda；不在命令里手动 activate。激活按所选服务器配置，失败停止，不在错误环境继续。
- GPU 前调用 `resource_query(resource='gpus')`，选空闲卡，通过 gpus 设置 CUDA_VISIBLE_DEVICES；查询不是资源预留。
- 代码放 CODE_ROOT/<项目>，数据/权重/结果/日志放 DATA_ROOT/<项目>/{data,checkpoints,results,logs}。Conda 路径不扩大写入授权；缺环境、工具、依赖先报告，不自动安装。

本主题的指南查询默认只读本地配置与通用操作摘要，不加载单机说明正文；仅显式 `verbose=true` 才读取所选服务器说明。指南查询均不联网、不登录、不执行说明命令；上述 resource_query/exec/job_control 会按需连接服务器。v3 的 roots/Conda 仅来自所选服务器完整独立配置，不从全局或其他服务器继承。名录不等于已配置；configured=false 时不补 roots/Conda，也不据此直接执行。说明不是实时状态，有差异先经授权只读核对。

需要单机正文时调用 `get_guide(topic='environment', verbose=true)`，查看所选说明及来源详情；按 next_line 续读时保持 `verbose=true`，需要时增加 max_lines。说明缺失返回 server_notes_available=false，不创建文件。配置格式、旧版本、权限与维护历史见 `get_guide(topic='maintenance')`；长服务器记录仅放外部 server-guides/<服务器名>.md，不在操作首页重复。

# ui — 界面（Tk viewer/host_ui / 悬浮窗与面板刷新 / 热键 / 对话框 / 绘制与异常保护 / splash / ui_common）

新条目格式：`ui-序号｜一行现象｜关联测试文件路径`（序号从 001 起，无对应测试写 `—`）。
以下"示例"仅演示新格式；历史条目以旧编号原样保留在末节，不重编号。

示例（演示新格式）：
- `ui-001｜UI 基建（excepthook/色板/ttk 风格）收拢 ui_common.py｜tests/test_ui_common.py`

ui-002｜断线/重连状态跃迁作废帧缓存并递增序号，poll 判据含状态维度——「已断开，正在重连…」可达｜tests/test_viewer_poll_backoff.py（仅桩侧）+ tests/test_bugfix_20260920_t05_viewer.py（真实 Channel 三处跃迁 + poll 判据，补 T-05）
ui-003｜登录等待超时/中断标记请求作废（done 置位）并与「用户取消」区分，不再幽灵框复活/谎报取消/30s 静默冷却｜—
ui-004｜post_to_ui 投递失败只留痕，不再在工作线程就地执行控件操作｜—
ui-005｜账户管理窗单例守卫（连点不再叠 Toplevel）｜—
ui-006｜配置子节读取收口 _section()，标量节不再让 GUI 构造崩溃/设置不保存｜—
ui-007｜listen_host 非法值兜底改为 127.0.0.1（与默认/迁移/文案一致）｜—
ui-008｜诊断包导出移入工作线程 + data_dir 为 None 明确提示 + 可重入守卫｜—
ui-009｜UNSHARE 异步发送、切源控制消息超时 5s→1.2s（主线程不再冻结 5–10 秒）｜—
ui-010｜切源/重连清空帧率与延迟样本（P50/P95/fps 不再混两个源）｜—
ui-011｜关键帧与登录冷却改用单调钟（墙钟后跳不再永久静默）｜—
ui-012｜画面绘制失败日志节流（首帧 traceback + 每 10 秒汇总），不再每帧写盘｜—
ui-013｜旧共享会话清理移出 _share_lock（join 不再挡接收线程）｜—
ui-014｜悬浮窗定位宽度含状态叠加行（长队名/P95 不再把窗口推出屏幕）｜—
ui-015｜热键兜底注销改为留痕（UnregisterHotKey(None) 是空操作，注释与实现不再漂移）｜—
ui-016｜账户面板 hint 随列表清空（不再只写不擦）｜—
ui-017｜日志 handler 单份挂载 + 队列有界 + 退出摘除｜—
ui-018｜viewer 面板不再继承 host 基础 Treeview/Combobox 样式（§8 外观口径）｜—
ui-019｜B4 更新提示改走 _post_ui 收口（不再绕开跨线程 UI 调度）｜—
ui-020｜DPI 感知声明提到建 splash 之前（第 36 条回退修复，返回值记日志）｜tests/test_startup_order.py
ui-021｜观看端导出诊断包改走 diag-export 工作线程 + _diag_exporting 重入守卫 + data_dir 缺失明确提示（ui-008 此前只做在共享端）｜—
ui-022｜配置子节判型收口到 cfg_section()/load_config 出口校验：get_snapshot 等六处不再因标量节抛 AttributeError 让控制台永久陈旧｜—
ui-023｜_store_frame 对 fps/延迟列表的裁剪收进 self.lock，与 _reset_stats_locked 的 clear 不再竞争（IndexError 不再被误判断线重连）｜—
ui-024｜凭据队列淘汰改独立 _cred_evicted 标志：不再谎报「用户取消登录」、不再给无辜频道设 30 秒静默｜—
ui-025｜switch_source 把 WATCH 与 REQ_KEYFRAME 的失败处理分开：关键帧请求超时不再回滚已生效的订阅（标签与画面不再长期错位）｜—
ui-026｜认证失败不再无条件把 auth_msg 覆写成「需要登录后观看」，_authenticate 的具体真因在面板/poll/日志可见｜—
ui-027｜_reset_stats_locked 一并清 round_trip_ms（第 12 条补齐 RTT 半边，断开态不再显示上一条连接的 RTT）｜tests/test_bugfix_20260920_t05_viewer.py
ui-028｜热键切鼠标穿透后回写面板 _click_var，勾选框与实态一致、再点不再是空操作｜—
ui-029｜poll 纯文字分支也落账 serial/idx/status，断线态下 15→33→50ms 空闲退避恢复生效｜tests/test_bugfix_20260920_t05_viewer.py
ui-030｜字符串 capture.monitor 经 safe_int：图形控制台不再构造失败并静默回落到无窗口（console=False）｜—
ui-031｜叠加文本变长后重新定位悬浮窗（ui-014 只改宽度来源、未改触发条件）｜—

ui-032｜面板让位补窄屏兜底：收窄面板到可用宽度（下限 320）/ 纵向躲到小窗下方｜tests/test_panel_float_no_overlap.py
ui-033｜面板纵向适配：y 钳进 [边距, 屏高-面板高-边距]（footer 不越出下缘）｜tests/test_panel_float_no_overlap.py
ui-034｜_panel_user_moved 提供复位入口（_panel_show 清标记与几何缓存后重新让位）｜tests/test_panel_float_no_overlap.py
ui-035｜拖动悬浮窗同步 _float_left 并重新让位（面板不再按失效左缘定位）｜tests/test_panel_float_no_overlap.py
ui-036｜run() 移植分支逐条独立 try（尺寸复位不再被前两条异常跳过）｜tests/test_viewer_splash_root_reset.py
ui-037｜get_snapshot 的 port 过 safe_int（GUI 的 %d 格式化不再每 500ms 抛 TypeError 冻住面板）｜—
ui-038｜splash 之后的异常路径先收掉幽灵置顶窗（viewer/host 两侧）｜tests/test_viewer_splash_root_reset.py
ui-039｜import codec（→av）从 viewer 顶层移入 _load_heavy（splash 收益不再被吃掉一半）｜—
ui-040｜update_check 勾选即触发一次后台检查（不再等下次启动）｜—
ui-041｜_on_panel_configure 变化判定与定位统一用请求尺寸（拖拽面板后不再脱节）｜tests/test_panel_float_no_overlap.py
ui-042｜面板几何加「未变即跳过」缓存（状态文本变化不再做冗余 Tcl 下发）｜tests/test_panel_float_no_overlap.py
ui-043｜悬浮窗按屏高上限同比例缩小宽高（竖长采集区/超宽 display_width 不再越出屏幕）｜—
ui-044｜HostConsole 构造失败时销毁已建的 Tk root（回退命令行不再留无响应空窗）｜—
ui-045｜账户面板 refresh 加异常保护（手改 created 不再让面板永久空白且零提示）｜—
ui-046｜删除死接口：FrameEncoder(width,height)、VideoEncoder(rate_control) 及 cbr 死分支、frame_sent/_rebuilt_at_frame；palette/mask_secret 经复核保留（见修复记录 §7）｜tests/test_optimize_stage2.py + tests/test_ui_common.py

第 8 轮（2026-10-10，`docs/audit/round8/`）：

ui-047｜`_apply_probe_proto` 的 `_chal_capable` 对 `proto[1]` **缺类型保护**：同一函数第 426 行已按"真 int 且非 bool"把次版本收进 `host_minor`，第 431 行却仍拿原始 `proto[1]` 比大小——服务端回包写成 `[2, "4"]` / `[2, null]` 时抛 `TypeError`，被 `_authenticate` 的 except 记成「认证通信失败: '>=' not supported…」，每次重连复现，且这次调用的状态是**半更新**的（`_host_minor`/`_expect_seq` 已覆盖、`_chal_capable` 保持旧值）。改成 `try/except TypeError → False`——**刻意不收窄判据**，否则会把 JSON 里的 `[2, 4.0]`（float）从 True 翻成 False，而那与本条无关｜tests/test_round8_net_ui.py

ui-048｜net-046 新增调用点的注释把**可达路径写反**：注释声称它服务"带凭据的 LOGIN/REGISTER"，实际只有 `Act.PROBE` 分支（`_anon_ok` 重连与首次无凭据探测）能走到；带凭据的登录在 `_chal_capable is None` 时必先经 1086 分支的探针。调用点本身**必要且正确**，只订正注释——否则下一位维护者按注释推理会改错地方｜tests/test_round8_net_ui.py

第 9 轮（2026-10-10 后，"部署与更新 / 观看端体验"增量）：

ui-049｜更新提示只有一句话、没有出口：`check_update` 的返回文案不带地址，「关于」窗口的文档链接是不可点的纯 Label——用户知道有新版，还得自己搜仓库。现文案带 release 页面地址、两端发现新版时出现「前往下载 / 下载新版」按钮（`update_check.open_url` 只放行 http(s)），浏览器拉不起来时自动复制地址；顺带修掉一个同族缺口：共享端取消勾选「检查更新」时，状态栏里刚发现的提示会被"更新检查已关闭"直接覆盖｜tests/test_round9_update_links.py

ui-050｜悬浮窗宽度/透明度只能拖两个滑块；且启动时的配置夹紧口径（宽度 1~4096、alpha 0~1）与滑块口径（160~960、30%~100%）不同，手改过的配置能绕过滑块下界。新增「大宽屏 / 标准 / 小地图」布局预设（按屏幕可用宽夹紧、透明度守 30% 下限），并把四处字面量收成 `WIDTH_MIN/MAX`、`ALPHA_MIN/MAX`｜tests/test_round9_layout_presets.py

ui-051｜观看端「一键诊断」只能复制纯文本，贴进聊天工具后折成一团。新增「复制富文本」（CF_HTML），不支持时退回纯文本并在状态栏说明｜—（纯 UI，Tk 剪贴板依赖；未进 CI）

ui-052｜ui-042 的"几何未变即跳过"只比位置串：位置不变而**高度**变了（新增行、状态文本换行）时面板被钉在旧高度、底部留空白。现在同位置下补比实际宽高（`_panel_auto_size`），记过尺寸之前保持 ui-042 的跳过行为｜tests/test_panel_float_no_overlap.py（原用例仍绿，未新增专测——现有夹具的宽高恒定，钉不住"高度变化"这一面）

第 12 轮（2026-10-23，协议 v2.5 质量反馈闭环）：

ui-053｜共享端控制台「已连接观看端」表看不到**观看端那头的实际体验**：表里只有本端的发送速率与累计流量，而"我这发得挺顺、他说卡"这类故障在旧表里完全看不出来。新增"观看体验"列（每个在线观看端的 RTT / 积压 / 丢帧），三种状态分得开：未上报（旧版观看端或反馈关着）/ 已过期（>10s 没上报，该端掉线或卡到发不出）/ 有数据｜tests/test_round12_quality_feedback.py（`_fmt_quality` 的行为经 `check_release` 之外的独立用例间接覆盖；该函数本身是纯格式化，未单列专测）

ui-054｜观看端悬浮窗状态行只显示 fps 与延迟，用户**无法分清"网络差"与"本机解码慢"**：两者都表现为"卡"。现在积压 ≥200ms 或丢帧 ≥1% 时如实标出（"积压 850ms" / "丢帧 3.2%"），与上报给共享端的是同一组数｜tests/test_round12_quality_feedback.py

## 历史（旧编号，冻结）

> 逐条来自 `docs/audit/README.md` 冻结对照表，归属为 ui 的条目。一行一条 `第 N 条｜简述`。

- 第 8 条｜切源未清 frame_serial，悬浮窗仍显示上一个人画面
- 第 12 条｜fps/RTT 断流后锁存旧值，死频道仍显示 30fps·12ms
- 第 15 条｜host 为 windowed 且全进程无 excepthook，崩溃无弹窗无日志
- 第 34 条｜_set_status 收下 error 参数后完全忽略，成功失败无差别
- 第 35 条｜关鼠标穿透清掉 WS_EX_LAYERED，透明度静默失效
- 第 36 条｜全进程从未声明 DPI 感知，缩放下悬浮窗与文字皆糊
- 第 37 条｜host 控制台两条永不合并的刷新链，表格每半秒双重重建
- 第 38 条｜一次异常让 _refresh 永久停在旧值，控制台与现实脱节
- 第 39 条｜面板 withdraw 后刷新仍全速跑，不可见地白烧 CPU
- 第 40 条｜Treeview 全删全建不调 see，滚动位置每半秒被拽回顶部
- 第 41 条｜全局热键过度占用（Alt+数字/旋转冲突），部分注册失败不报
- 第 42 条｜热键切 active_idx 而面板跟 _panel_selected，非同一频道
- 第 43 条｜单击即置 user_moved，悬浮窗永久失去自动贴右上角
- 第 44 条｜向导点"跳过"不落盘，每次启动重弹且默认频道不保留
- 第 45 条｜面板隐藏 + 穿透时控制台唯一入口（右键）失效找不回
- 第 46 条｜登录框 wait_window 嵌套期间悬浮窗完全停止绘制
- 第 58 条｜host 日志框只 insert 不删，多小时后会话内存无上限
- 第 60 条｜主线程 join(2.0)/wait 硬冻界面，退出按频道最多卡 2N 秒
- 第 64 条｜拖一次滑块触发几十上百次整份写配置 + 悬浮窗全量重绘
- 第 65 条｜配置字典被两把不同锁保护，后写用陈旧快照覆盖前写
- 第 86 条｜splash 带 root 路径下异常时窗口销毁不了，变关不掉的置顶无边框窗
- 第 91 条｜面板预览/列表刷新函数体无异常保护，一帧异常形状即永久停更
- 第 92 条｜热键/诊断线程绕过 _post_ui 直接 root.after，退出瞬间有崩/挂险
- 第 94 条｜新增频道不校验地址，localhost 与 127.0.0.1 并存致无限弹登录框
- 第 98 条｜绘制路径每帧重算并下发窗口位置 + 无条件 reconfigure 状态标签
- 第 99 条｜gen_assets 字体路径硬编码回退豆腐块，且无提示覆盖两个跟踪资源
- 第 108 条｜viewer UI 操作队列化（_post_ui 只入队）+ 可中断退避 Event + 凭据队列限长
- 第 115 条｜C4 观看端两棵树改增量刷新，只更新值变化的行
- 第 117 条｜C8/C10 热键注册结果上屏、频道步进回绕、穿透样式不抛、退出释放热键
- 第 133 条｜splash 提前到重依赖之前（cv2/av 延迟加载）
- 第 136 条｜UI 基建（excepthook / 色板 / ttk 风格）收拢至 ui_common.py

### v2.1 · UI 迁至 PySide6（2026-11-12）

- **v2.1-1｜框架换代**：Tk 的圆角/阴影/动画只能靠 `element_create`+PhotoImage
  伪造，做不出 KOOK/OOPZ 那种联机语音平台观感。新增 `ui/` 包（`tokens` / `theme` /
  `widgets` / `dialogs` / `splash` / `dpi` + `ui/viewer/` + `ui/host/`），两端界面重做。
  协议、配置、采集、编解码**一律未动**，故互连矩阵不变
  ｜`tests/test_ui_tokens.py`、`tests/test_ui_widgets.py`
- **v2.1-2｜对比度按算式定并锁死**：方案初值里 `FG_TERTIARY` 3.30、强调色 hover
  调亮后白字 4.03，均不达标。改为 `FG_TERTIARY`=3.98、`ACCENT_HOVER` 变深(5.93)、
  `ACCENT_PRESSED`(6.63)、前景强调单独用 `ACCENT_TEXT`(5.64)。
  `CONTRAST_REQUIREMENTS` 表驱动，新增前景色自动纳入检查｜`tests/test_ui_tokens.py`
- **v2.1-3｜共享请求提示改非模态**（v2.0 §P2）：模态框挡住悬浮窗背后的游戏画面，
  在游戏里点错就是一次挂机风险。用 `NonModalNotice` + `WA_ShowWithoutActivating`
  （不抢焦点，否则游戏里按的键会被吃掉）｜`tests/test_ui_dialogs.py`
- **v2.1-4｜DPI 交接给 Qt，但不以 `enable_dpi_awareness()` 返回值为结论**：实测该函数
  在进程已是 PER_MONITOR 时同样返回 True（其二级回退 `SetProcessDpiAwareness(2)`
  幂等成功）。判据改为复查上下文等级（`declared_per_monitor_v2`）。另实测：宿主
  （如 Windows Terminal）把子进程锁在非 V2 时，手动声明与 Qt 的声明**都会失败**，
  调换顺序救不回来——不是代码缺陷｜`tests/test_ui_dialogs.py`
- **v2.1-5｜`ctypes.c_int` 不可哈希导致静默缺陷**：`{0:"UNAWARE",...}.get(value)`
  会抛 `TypeError` 被 except 吞掉，表现为"读 DPI 等级永远返回 None"
  （日志里等级恒为"未知"）。改为取 `value.value`｜`tests/test_ui_dialogs.py`
- **v2.1-6｜`QObject.singleShot` 不存在**（那是 `QTimer` 的静态成员）：Toast 写成
  `QObject.singleShot(...)` 会在第一次弹提示时抛 `AttributeError`，
  等于提示条完全不工作｜`tests/test_ui_widgets.py`
- **v2.1-7｜ui-043 在 Qt 下真的失效过**（重新实现时漏了把尺寸应用到窗口）：Tk 版
  `label.pack()` 后窗口跟着内容涨，Qt 的 QLabel 不会自己撑开窗口。症状：竖长画面
  算出了正确的 64x1280 pixmap，窗口却停在 480x1291。补上"按计算结果 resize"
  ｜`tests/test_ui_overlay.py`
- **v2.1-8｜ui-043 的等比缩小不收敛**：`disp_w` 有 64 下限，极端竖长比下单轮被卡住
  （200x4000 按 720 屏高算，一轮压到 64 下限，反算 new_h 仍 1280）。改为循环收敛。
  另修正约束对象：ui-043 该约束**窗口总高**（画面+状态行），只按画面算会整体溢出
  （400x2000 实测到 731 > 720）｜`tests/test_ui_overlay.py`
- **v2.1-9｜`Channel` 与 UI 解耦**：`Channel`（52 方法、约 2000 行）原本直接读
  `owner._cred_requests` / `_post_ui` / `_panel_set_status` / `_on_peers_changed` /
  `_ask_share_invite` / `_save_channels`，等于业务对象知道 UI 内部结构。
  新增 `ui/viewer/port.py` 收成窄协议，`viewer.py` 配"新名优先、旧名回退"取用函数
  ｜`tests/test_ui_contract.py`
- **v2.1-10｜Mock 让"新名优先"失效**（真回归）：`getattr(owner,"ask_share_invite",None)`
  对 `MagicMock` 恒返回子 Mock（callable），于是新名永远"存在"、真实方法一次不调——
  实测让 `test_v2_room.py` 两个用例从绿变红。判据改为"属性真实定义在实例或类层次上"
  ｜`tests/test_ui_contract.py`
- **v2.1-11｜第 115 条/C4 增量刷新在 Qt 下重新实现**：行数不变时按对象 identity
  复用控件，不全删全建（否则选中丢失、滚动被拽回顶部、多客户端时可见闪烁）
  ｜`tests/test_ui_panel.py`
- **v2.1-12｜`set_width_value` 必须屏蔽信号**：否则
  `set_display_width → 面板同步 → width_changed → set_display_width` 成环，
  表现为"拖动一次滑块配置被写盘几十次"｜`tests/test_ui_panel.py`
- **v2.1-13｜打包**：spec 从 `excludes` 移除 Qt 相关项、改 `collect_all('PySide6')`，
  并加 `platforms\qwindows.dll` **产物硬校验**——缺它的表现是"双击 exe 毫无反应"，
  在 exe 里看不出任何错误｜—（需实际构建验证，本轮不构建）
- **v2.1-14｜`ui/` 一度是 lint 盲区**（第三次复发的同类缺口）：纳入
  `ruff check *.py tests ui` 后实测立刻查出 12 处违规（9 处未使用导入 +
  3 处 B905 无 strict 的 zip）。范围与理由写进 `pyproject.toml` 顶部｜—
- **v2.1-15｜`Qt` 允许改窗口标志重建原生窗口**：`PanelWindow.set_topmost` 改完标志
  后已显示的窗口必须重新 `show()`，否则窗口消失——这与 Tk 的
  `attributes("-topmost")` 行为不同｜`tests/test_ui_dialogs.py`
- **v2.1-16｜`OverlayWindow.show_text` 未作废尺寸缓存**（真缺陷，迁移引入）：
  `show_text` 清图改字后尺寸基准已变，但 `_last_pos_size` 仍是照片时期的 `size_key`。
  下一帧画面恢复时若尺寸恰好相等就跳过定位，窗口停在文字尺寸的位置上（画面被裁或
  错位）——正是第 98 条当年要防的症状。Tk 版靠 `ViewerApp._show_text` 置空自己的
  字段规避，迁移把缓存搬进 overlay 时没搬这一步｜`tests/test_item98_draw_cache.py`
- **v2.1-17｜面板缺"下载新版"按钮**（真缺陷，迁移引入）：`ui/viewer/panel.py` 的
  footer 只有状态栏 + 三个按钮，第 9 轮加的更新入口没搬过来，于是"发现新版"只落成
  状态栏一句话、用户没有可点的地方。补 `set_update_hint(msg)` 与按钮，
  `ViewerApp._set_update_hint` 恢复真实接线（不再是降级记账）
  ｜`tests/test_round9_update_links.py`
- **v2.1-18｜面板窄屏失去纵向避让层**（真缺陷，迁移时"从简"引入）：`_panel_layout`
  一度只剩"贴屏幕左缘"，横向放不下时面板会**盖住悬浮窗**——用户点不到小窗，也就
  没法再拖它。补回"纵向躲到小窗下方"的兜底（`_float_rect()` 在 Qt 下能直接给出
  真实矩形，这层可以也应当保留）｜`tests/test_panel_float_no_overlap.py`
- **v2.1-19｜`_Clipboard` 的裁决依据错导致顺序依赖**（真缺陷，全量回归暴露）：
  原先按"有没有 QApplication"选路，而全量套件里只要前面某个用例建了 QApplication，
  `QApplication.clipboard()` 就返回**真实系统剪贴板**，测试注入的假窗口被绕过——
  症状是"单独跑绿、全量跑红"，很像随机失败。裁决依据改为"窗口对象是否提供剪贴板
  能力"，与执行顺序无关｜`tests/test_v2_invite_wiring.py`
- **v2.1-20｜无 QGuiApplication 时建控件是进程级崩溃，不是 Python 异常**：
  实测退出码 `0xC0000409`，runner 拿不到任何结果、表现为"测试跑到一半无声消失"。
  凡是绘制链（QPixmap/QImage）会走到的测试文件，必须在**模块级**先建 QApplication
  ｜`tests/test_optimize_stage0.py`、`tests/test_optimize_stage1.py`、
  `tests/test_item91_panel_guard.py`
- **v2.1-21｜`QImage(ndarray, …)` 在非对齐行宽下是进程级崩溃**（真缺陷，真实窗口暴露）：
  `show_frame` 与 `_preview_pixmap` 都用 `QImage(frame.data, w, h, w*3, Format_BGR888)`
  直连 numpy 缓冲。这个构造在 PySide6 下**不持有 Python 侧所有权**，只记裸指针；
  当行宽 `w*3` 不是 4 的倍数（实测 854×3=2562）时，后续任一次读像素
  （`scaled` / `QPixmap.fromImage`）都会**访问越界直接崩进程**——不是 Python 异常，
  `try/except` 完全兜不住，日志里只剩一句"程序异常退出"，崩溃点还会随代码改动在
  几个调用之间漂移。改为让 QImage **自己分配内存**（`QImage(w,h,fmt)`）再用
  `np.frombuffer(img.bits())` 写像素，未对齐时**逐行**写（QImage 的
  `bytesPerLine()` 会做 4 字节补齐：2562→2564，整块拷会让画面斜切）
  ｜`tests/test_ui_overlay.py::TestShowFramePixelPath`（新增 4 例：非对齐宽/高、
  对齐宽、非连续视图）
- **v2.1-22｜非 C 连续帧曾让悬浮窗"一帧都画不出来"**（真缺陷，真实窗口暴露）：
  PyAV 的 `VideoFrame.to_ndarray()` 返回按 AVFrame 行对齐的数组，`strides[0] > w*3`，
  不满足 buffer 协议的 C 连续要求，`QImage` 构造直接抛
  `BufferError: underlying buffer is not C-contiguous`，被 `show_frame` 的 except
  吞成「画面绘制失败，跳过该帧」（实测 10 秒 667 条）。阴险之处：`w*3 % 32 == 0`
  的宽度（1920→5760）恰好连续，本机全屏采集看不出问题，换采集区域才炸。
  现在先 `np.ascontiguousarray` 归一
  ｜同上（`test_non_contiguous_input_is_accepted`）
- **v2.1-23｜客户端列表因 `addr` 是元组而整块不刷新**（真缺陷，迁移引入）：
  `ClientInfo.addr` 是 socket 的 `(ip, port)` **元组**。Tk 的 `Treeview` 插入时
  自己 `str()` 化，旧版看不出问题；Qt 的 `QLabel.setText` 严格只收 `str`，于是每次
  500ms 轮询都抛 `TypeError`，被 `_poll` 的兜底吞成一行「状态刷新失败」——表现为
  **只有客户端列表不刷新，其余状态全正常**，极易误判成网络问题。新增 `_fmt_addr`
  统一格式化；同时给 `_poll` 的 except 补上 `exc_info=True`（原来只打 `str(e)`，
  PySide6 的类型错误只有一行、既无调用点也无控件名，只能靠猜）
  ｜`tests/test_ui_panel.py`（间接覆盖；`_fmt_addr` 为纯格式化，未单列专测）
- **v2.1-24｜输入框在深色主题下"看不见"**（真实观感缺陷）：
  `QLineEdit` 等输入控件是 `border: none` + `BG_INPUT(#0F0F14)`，而卡片底
  `BG_RAISED(#1A1A21)` 与它的对比度只有 **1.1:1**，共享端「传输/采集」两页的
  监听地址、fps、JPEG 质量、缩放系数与右侧纯文本标签糊在一起，用户分不清哪些能编辑。
  同一份 QSS 里 `QCheckBox::indicator` 带了 1px 边框，所以复选框一眼可见、输入框反而
  消失——这个对照本身就证明缺的是边框而不是配色。补 `1px solid DIVIDER`，聚焦时
  边框转强调色 ｜`tests/test_ui_tokens.py::test_输入框必须带边框`（锁"存在可见描边"，
  不锁具体色值）

# Luozi v2.2 P2：HedgedGrounder 单请求 vs hedge2 真实 API 基准

- 生成时间：2026-12-17T16:43:14+08:00（Asia/Shanghai）
- 产品版本：`2.1.1-dev`；实验阶段：`complete`；耗时：88.4 s
- 模型：`qwen3-vl-plus` @ max_width=1024；目标数：28；数据集：`datasets/synth_grounding`（合成基准）
- API key 仅由 `server.load_api_key()` 读入内存，未打印、未写入任何产物。

## 1. 结论摘要

**建议：不默认启用**（verdict=`no_clear_benefit`）

未观察到稳定的并发收益：p50 变化 -6.5%（single 1192→hedge 1270ms），p95 变化 2.4%（single 1903→hedge 1858ms），10/28 个目标更快、18/28 个更慢，hit 变化 +0，而总 token 约为 2.0x。可能原因：同一账号/服务端排队使并发请求串行化，或网络抖动大于并发收益。建议不启用（默认关闭，LUOZI_HEDGE 保持 0）；如服务端并发/账号配额变化后可复测，再决定是否作为 opt-in 试验。

| 维度 | single | hedge2 | 说明 |
|---|---:|---:|---|
| hit（命中数 / 28） | 28 | 28 | 预测点落入 GT bbox 即命中 |
| ok 成功数 / 失败数 | 28 / 0 | 28 / 0 | 失败计为 miss |
| latency mean (ms) | 1304.0 | 1358.7 | 调用方墙钟，全部调用 |
| latency p50 (ms) | 1192.4 | 1270.2 | 线性插值分位数 |
| latency p95 (ms) | 1903.2 | 1857.7 | 同上 |
| total tokens | 22724 | 45448 | hedge/single = 2.00x |
| 估算成本 (CNY) | 0.0294 | 0.0587 | 标价估算，非账单 |

- 配对对比：**10** 个目标 hedge2 更快、**18** 个更慢、0 个持平（共 28 对）。
- 配对 delta（single − hedge，正=hedge 更快）：mean -54.7 ms，median -59.1 ms；p50 变化 -77.8 ms（-6.5%），p95 变化 45.5 ms（2.4%）。
- 命中差异：both hit 28；single only 0；hedge only 0；neither 0。

## 2. 口径与协议

- **条件**：`single` = 1 个独立 ApiGrounder、每次 1 个真实 HTTP 请求；`hedge2` = `HedgedGrounder([hedge_a, hedge_b], hedge_n=2)`，两个互相独立的 ApiGrounder（各自 `requests.Session`/连接池），每次并发 2 个 HTTP 请求，第一个 `ok=True` 立即返回、晚到败者丢弃。
- **关闭干扰项**：三个实例均 `cache_enabled=False, roi_enabled=False, warmup_connection=False, keepalive=True`（`warmup_connection=False` 表示不调用 ApiGrounder 内置连接预热）；实测 flags：`{"single": {"model": "qwen3-vl-plus", "max_width": 1024, "keepalive": true, "cache_enabled": false, "roi_enabled": false, "warmup_connection": false, "timeout_s": 40.0}, "hedge_a": {"model": "qwen3-vl-plus", "max_width": 1024, "keepalive": true, "cache_enabled": false, "roi_enabled": false, "warmup_connection": false, "timeout_s": 40.0}, "hedge_b": {"model": "qwen3-vl-plus", "max_width": 1024, "keepalive": true, "cache_enabled": false, "roi_enabled": false, "warmup_connection": false, "timeout_s": 40.0}}`；独立 Session：`{"instances": 3, "distinct_session_objects": true, "note": "single / hedge_a / hedge_b 各自一个 ApiGrounder 实例、各自一个 requests.Session 与独立连接池；无共享 Session。"}`。
- **预调用**：ApiGrounder 内置连接预热关闭（warmup_connection=False，未调用 .warmup()）；统计前三个实例各自对样本外目标做 1 次真实预调用，用于吸收 TCP/TLS/模型冷启动；预调用不计入目标统计，其 token 单列于 prewarm_tokens。
- **顺序**：逐目标交替：偶数下标先 single 后 hedge2；奇数下标先 hedge2 后 single。每次 hedge2 返回后先等该次两路请求都结束并记账 token，再进入下一条件；drain 等待不计入 latency。
- **latency**：调用方墙钟（perf_counter）：single=RecordingGrounder.locate 外层；hedge2=HedgedGrounder.locate 外层（含线程池派发、等待首个成功、结果拷贝）；均不含 drain 等待。p50/p95 用线性插值分位数。主口径为 all_calls（失败也计入耗时）；另给 ok_only。
- **hit**：result.ok=True 且预测点 (x,y) 落在 ground_truth.bbox_xyxy 内（闭区间）即 hit；失败（ok=False）计为 miss。center_error_px=预测点到 GT bbox 中心的欧氏距离（仅 ok=True 时有值）。
- **tokens**：每次真实 HTTP 响应 usage 的 prompt_tokens/completion_tokens/total_tokens；hedge2 为两路实际调用之和（含败者），drain 后记账；失败若带 usage 也计入。calls=实际记录到的底层调用数（若败者在开始前被取消则 <2）。
- **定价**：qwen3-vl-plus 公开目录价：输入 1 元/M、输出 10 元/M；仅作相对量级估算（未扣缓存/免费额度）。
- **重试**：不重试：每次调用最多 1 次 HTTP 请求（ROI 关闭→仅 full 帧；ApiGrounder 无内建重试）；失败如实计入，不剔除、不补跑。
- **样本**：确定性分层选择（非随机，沿用 api_ab_probe.py 的 28 目标样本）：6 张图、9 种 kind、4 个英文指令、明/暗主题；不代表全量 76 个目标的总体无偏估计；实际 28 个：`light_web_article__nav_finance, light_web_article__search_button, light_web_article__inline_link, light_web_article__hot_workplace, light_web_article__action_star, dark_web_console__rail_settings, dark_web_console__refresh_button, dark_web_console__search_input, dark_web_console__tab_alerts, dark_web_console__export_button, light_desktop_files__desktop_projects, light_desktop_files__task_browser, light_desktop_files__title_search, light_desktop_files__new_folder_button, light_desktop_files__side_docs, dark_web_settings__back_button, dark_web_settings__nav_general, dark_web_settings__display_name_input, dark_web_settings__auto_update_toggle, dark_web_settings__language_dropdown, light_web_login__account_input, light_web_login__password_eye, light_web_login__remember_checkbox, light_web_login__login_button, dark_web_modal__modal_close, dark_web_modal__plan_details_link, dark_web_modal__modal_cancel, dark_web_modal__modal_confirm`。
- **覆盖**：`{"images": {"dark_web_console.png": 5, "dark_web_modal.png": 4, "dark_web_settings.png": 5, "light_desktop_files.png": 5, "light_web_article.png": 5, "light_web_login.png": 4}, "kinds": {"button": 5, "checkbox": 1, "dropdown": 1, "icon_label": 2, "icon_only": 8, "input": 3, "tab": 1, "text_link": 6, "toggle": 1}, "languages": {"en": 4, "zh": 24}}`。

## 3. 逐目标结果

| # | 目标 id | single ms / hit / x,y | hedge2 ms / hit / 胜者 / x,y | 胜者底层 ms | 败者底层 ms | 败者晚于返回 ms | single tokens | hedge2 tokens |
|---:|---|---|---|---:|---:|---:|---:|---:|
| 0 | `light_web_article__nav_finance` | 1092.0 / ✅ / 264,39 | 1132.0 / ✅ / hedge_a / 264,38 | 1131.4 | 1146.5 | 15.4 | 806 | 1612 |
| 1 | `light_web_article__search_button` | 1054.0 / ✅ / 865,38 | 2849.6 / ✅ / hedge_b / 865,38 | 2848.7 | 3109.2 | 260.0 | 809 | 1618 |
| 2 | `light_web_article__inline_link` | 1188.6 / ✅ / 217,497 | 1461.2 / ✅ / hedge_a / 217,497 | 1460.7 | 1887.4 | 426.9 | 810 | 1620 |
| 3 | `light_web_article__hot_workplace` | 1096.8 / ✅ / 861,188 | 1120.0 / ✅ / hedge_a / 861,188 | 1119.6 | 1548.1 | 429.1 | 815 | 1630 |
| 4 | `light_web_article__action_star` | 1279.5 / ✅ / 121,554 | 1573.2 / ✅ / hedge_a / 122,553 | 1572.8 | 1627.1 | 54.4 | 813 | 1626 |
| 5 | `dark_web_console__rail_settings` | 1075.4 / ✅ / 40,239 | 1215.8 / ✅ / hedge_b / 40,239 | 1215.2 | 1461.0 | 245.5 | 807 | 1614 |
| 6 | `dark_web_console__refresh_button` | 1149.8 / ✅ / 614,35 | 1274.7 / ✅ / hedge_a / 614,35 | 1274.0 | 1529.3 | 255.4 | 808 | 1616 |
| 7 | `dark_web_console__search_input` | 980.3 / ✅ / 461,36 | 1144.4 / ✅ / hedge_b / 461,36 | 1143.5 | 1516.3 | 372.4 | 809 | 1618 |
| 8 | `dark_web_console__tab_alerts` | 1196.1 / ✅ / 954,111 | 1302.0 / ✅ / hedge_b / 954,111 | 1301.1 | 1346.6 | 45.0 | 812 | 1624 |
| 9 | `dark_web_console__export_button` | 1411.2 / ✅ / 912,299 | 1343.0 / ✅ / hedge_a / 912,299 | 1342.5 | 1517.6 | 175.6 | 812 | 1624 |
| 10 | `light_desktop_files__desktop_projects` | 1063.9 / ✅ / 80,91 | 1497.2 / ✅ / hedge_a / 79,91 | 1496.8 | 1500.5 | 3.9 | 812 | 1624 |
| 11 | `light_desktop_files__task_browser` | 2498.0 / ✅ / 480,613 | 1706.6 / ✅ / hedge_b / 482,614 | 1705.6 | 2083.5 | 377.3 | 809 | 1618 |
| 12 | `light_desktop_files__title_search` | 1055.5 / ✅ / 912,68 | 1176.4 / ✅ / hedge_b / 912,68 | 1175.7 | 1266.9 | 90.8 | 810 | 1620 |
| 13 | `light_desktop_files__new_folder_button` | 1921.3 / ✅ / 881,119 | 1130.3 / ✅ / hedge_b / 881,119 | 1129.5 | 1203.5 | 73.5 | 815 | 1630 |
| 14 | `light_desktop_files__side_docs` | 1538.7 / ✅ / 262,217 | 1568.3 / ✅ / hedge_a / 262,216 | 1567.8 | 1867.5 | 299.8 | 813 | 1626 |
| 15 | `dark_web_settings__back_button` | 945.9 / ✅ / 51,40 | 972.9 / ✅ / hedge_a / 51,40 | 972.5 | 1301.0 | 328.7 | 808 | 1616 |
| 16 | `dark_web_settings__nav_general` | 1169.1 / ✅ / 159,178 | 1122.5 / ✅ / hedge_b / 159,178 | 1121.7 | 1167.4 | 45.3 | 807 | 1614 |
| 17 | `dark_web_settings__display_name_input` | 1869.6 / ✅ / 781,240 | 1075.1 / ✅ / hedge_a / 781,240 | 1074.6 | 1271.8 | 197.3 | 810 | 1620 |
| 18 | `dark_web_settings__auto_update_toggle` | 1661.2 / ✅ / 912,412 | 1169.3 / ✅ / hedge_b / 912,412 | 1168.1 | 1267.5 | 98.6 | 817 | 1634 |
| 19 | `dark_web_settings__language_dropdown` | 1241.2 / ✅ / 781,321 | 1876.0 / ✅ / hedge_a / 780,321 | 1875.6 | 1951.4 | 76.2 | 812 | 1624 |
| 20 | `light_web_login__account_input` | 1082.2 / ✅ / 489,213 | 1294.1 / ✅ / hedge_a / 489,213 | 1293.7 | 1298.7 | 5.1 | 812 | 1624 |
| 21 | `light_web_login__password_eye` | 1250.7 / ✅ / 673,268 | 1328.9 / ✅ / hedge_b / 673,267 | 1328.3 | 1336.9 | 8.3 | 810 | 1620 |
| 22 | `light_web_login__remember_checkbox` | 1265.7 / ✅ / 365,319 | 1823.6 / ✅ / hedge_a / 365,319 | 1823.2 | 1870.2 | 47.1 | 819 | 1638 |
| 23 | `light_web_login__login_button` | 1370.6 / ✅ / 513,378 | 1126.7 / ✅ / hedge_b / 513,378 | 1126.0 | 1128.5 | 2.1 | 810 | 1620 |
| 24 | `dark_web_modal__modal_close` | 1103.8 / ✅ / 724,158 | 1265.7 / ✅ / hedge_a / 724,158 | 1265.2 | 4905.0 | 3640.0 | 815 | 1630 |
| 25 | `dark_web_modal__plan_details_link` | 1390.1 / ✅ / 512,404 | 1303.8 / ✅ / hedge_a / 512,404 | 1303.3 | 1825.9 | 522.7 | 818 | 1636 |
| 26 | `dark_web_modal__modal_cancel` | 1514.5 / ✅ / 397,463 | 1223.4 / ✅ / hedge_b / 397,463 | 1222.7 | 1272.5 | 49.4 | 814 | 1628 |
| 27 | `dark_web_modal__modal_confirm` | 1047.2 / ✅ / 627,463 | 967.9 / ✅ / hedge_b / 627,463 | 967.2 | 1103.5 | 135.9 | 812 | 1624 |

> `single ms` / `hedge2 ms` 为调用方墙钟（hedge2 不含败者 drain）；`胜者/败者底层 ms` 为两路各自 `ApiGrounder.locate` 的真实耗时；`败者晚于返回 ms` 为败者完成时刻减调用方拿到结果的时刻（>0 表示包装器确实未等待败者）。

## 4. 延迟分布与配对统计

| 指标 | single（单请求） | hedge2（并发 2 路） | 变化（hedge − single） |
|---|---:|---:|---:|
| 全部调用 latency · n | 28 | 28 | — |
| 全部调用 latency · mean (ms) | 1304.0 | 1358.7 | 54.7 |
| 全部调用 latency · p50 (ms) | 1192.4 | 1270.2 | 77.8 |
| 全部调用 latency · p95 (ms) | 1903.2 | 1857.7 | -45.5 |
| 全部调用 latency · min (ms) | 945.9 | 967.9 | 22.1 |
| 全部调用 latency · max (ms) | 2498.0 | 2849.6 | 351.6 |
| 仅 ok=True latency · n | 28 | 28 | — |
| 仅 ok=True latency · mean (ms) | 1304.0 | 1358.7 | 54.7 |
| 仅 ok=True latency · p50 (ms) | 1192.4 | 1270.2 | 77.8 |
| 仅 ok=True latency · p95 (ms) | 1903.2 | 1857.7 | -45.5 |
| 仅 ok=True latency · min (ms) | 945.9 | 967.9 | 22.1 |
| 仅 ok=True latency · max (ms) | 2498.0 | 2849.6 | 351.6 |

| 配对指标 | 值 |
|---|---:|
| 配对数 | 28 |
| hedge2 更快目标数 | 10 |
| hedge2 更慢目标数 | 18 |
| 持平目标数 | 0 |
| mean(single − hedge) ms | -54.70 |
| median(single − hedge) ms | -59.13 |
| mean 降低 ms | -54.71 |
| p50 降低 ms | -77.82 |
| p95 降低 ms | 45.54 |
| mean 降低 % | -4.2 |
| p50 降低 % | -6.5 |
| p95 降低 % | 2.4 |
| mean 加速比 single/hedge | 0.960 |
| p50 加速比 single/hedge | 0.939 |
| 逐目标 single/hedge 比值中位数 | 0.953 |

hedge2 内部拆解：

| 内部指标 | 值 |
|---|---:|
| 胜者底层耗时 mean / p50 / p95 (ms) | 1358.1 / 1269.6 / 1857.2 |
| 败者底层耗时 mean / p50 / p95 (ms) | 1654.0 / 1480.7 / 2750.2 |
| 败者晚于返回 mean / p50 / p95 (ms) | 295.8 / 117.2 / 489.9 |
| 同目标 败者−胜者 底层耗时 mean / p50 (ms) | 295.9 / 117.8 |
| 胜者下标计数 | {"0": 15, "1": 13} |
| 败者 ok / hit 次数 | 28 / 28 |
| 两路调用均记录到的目标数 | 28 / 28 |

## 5. 命中、失败与一致性

| 指标 | single | hedge2 |
|---|---:|---:|
| ok 成功数 | 28 | 28 |
| 失败数（HTTP/解析/异常） | 0 | 0 |
| hit 数 | 28 | 28 |
| hit rate | 100.0% | 100.0% |
| miss 数 | 0 | 0 |

- 一致性：both hit **28**；single only **0**；hedge only **0**；neither **0**。hit 差（hedge − single）= **+0**。
- 失败未重试、未剔除；`hedge2` 只要有一路成功且命中 GT 即计 hit（另一路失败不影响）；两路都失败才计为失败/miss。

## 6. Token 与成本

| 指标 | single | hedge2 | hedge/single |
|---|---:|---:|---:|
| 记录到的底层调用数 | 28 | 56 | 2.000x |
| 带 usage 的调用数 | 28 | 56 | — |
| prompt_tokens | 21987 | 43974 | 2.000x |
| completion_tokens | 737 | 1474 | 2.000x |
| total_tokens | 22724 | 45448 | 2.000x |
| 估算成本 CNY | 0.0294 | 0.0587 | 2.000x |

- 预调用（3 次，不计入上表）：calls=3，total_tokens=2427，估算成本 0.00316 CNY。
- 包含预调用的总消耗：total_tokens = 70599。
- hedge2 的 token 为两路实际调用之和（含败者）；因此并发省的是调用方等待时间，不是 token/费用。

## 7. 风险、限制与未覆盖项

- **样本小且非随机**：28 个 synth 目标（Pillow 合成界面，非真实桌面）；p95 只基于 28 个点，受单次抖动影响大；hit 差 1 个目标即 3.6 个百分点，不能外推为通用 hit 提升。
- **同一账号/服务端排队**：两路并发共享同一 API key 与配额；若服务端串行排队或限流，p50/p95 可能不降反升（本结果见上表，以实测为准）。
- **成本近似 2 倍**：每目标发 2 个完整请求（图像+prompt），token/费用与账号并发压力约 2 倍；败者通常也会跑完并计费（本实验为记账等其结束；生产里即使不等也不退费）。
- **胜者选择只看 ok 不看置信度**：HedgedGrounder 不做置信度/坐标一致性仲裁；胜者可能与 single 结果不同（见逐目标表 hit 差异）。若需要稳定性，应在更高层加置信度门控/复核（本任务不改 vision_policy/engine）。
- **败者线程不取消**：`ThreadPoolExecutor.shutdown(wait=False, cancel_futures=True)` 只取消尚未开始的任务；已在运行的败者请求会跑完并在后台丢弃结果（Python 线程池线程非 daemon，进程退出会等它们结束；单请求超时仍生效）。
- **单实例非并发安全假设**：每个 grounder 实例每次 locate 只由一路线程调用；若多线程同时调用同一个 HedgedGrounder，则由底层 ApiGrounder 的 Session 承受并发（本基准按顺序逐目标执行，未压测高并发）。
- **顺序交替而非随机**：按目标下标交替 single/hedge 顺序，减少时间漂移，但无法完全排除时段性网络抖动/服务端冷热变化。
- **未接入 engine**：本任务只交付 `grounding/hedge.py` 包装器 + 单测 + 基准；是否/何时在 engine 里包装由 engine 侧决定（env `LUOZI_HEDGE` 为 opt-in 开关，默认关闭）。

## 8. 建议与启用方式

- **默认策略**：默认关闭；`LUOZI_HEDGE` 默认 `0`（`is_hedge_enabled()` 返回 False，engine 不自动包装）。
- **建议**：未观察到稳定的并发收益：p50 变化 -6.5%（single 1192→hedge 1270ms），p95 变化 2.4%（single 1903→hedge 1858ms），10/28 个目标更快、18/28 个更慢，hit 变化 +0，而总 token 约为 2.0x。可能原因：同一账号/服务端排队使并发请求串行化，或网络抖动大于并发收益。建议不启用（默认关闭，LUOZI_HEDGE 保持 0）；如服务端并发/账号配额变化后可复测，再决定是否作为 opt-in 试验。
- **阈值口径**：{"latency_benefit": "(single_p50 - hedge_p50) >= max(30ms, 8% of single_p50) 且 faster > slower", "hit_ok": "hedge_hits >= single_hits", "tail_ok": "(single_p95 - hedge_p95) >= -5% of single_p95", "default_policy": "默认关闭（LUOZI_HEDGE=0）。即使观察到 latency 收益，也仅建议 opt-in：控制 ~2x token 成本与账号限流风险；无收益则不启用。"}
- **启用方式（待 engine 集成，本任务未改 engine）**：`LUOZI_HEDGE=1`（可选 `LUOZI_HEDGE_N=2`，`LUOZI_HEDGE_WARMUP_ALL=1`）；构造 N 个**独立** ApiGrounder 实例（各自 Session/连接池，避免共享 Session），再用 `HedgedGrounder(grounders, hedge_n=2)` 包装；`locate` 返回副本的 `extra` 带 `hedged / hedge_n / hedge_winner_index / hedge_elapsed_ms / hedge_winner_latency_ms` 等字段，便于 telemetry 统计胜者与收益。
- **关闭/回退**：`LUOZI_HEDGE=0` 或 `HedgedGrounder(..., enabled=False)` 或 `hedge_n<=1` 时透明代理，只调用第一个 grounder、不加 hedge 标注；也可直接不包装。
- **更稳妥的灰度**：仅在 API 模式、延迟敏感且非高频场景开启；观察 `extra.hedged` 调用占比、胜者下标分布与实际 token 账单后再决定是否扩大。

## 9. 复现与产物

```powershell
cd D:\APP\deepseek\许愿池\luozi
.\.venv\Scripts\python.exe -m unittest tests.test_hedge -v   # 20 个离线单测
.\.venv\Scripts\python.exe research\latency\hedge_probe.py --dry-run
.\.venv\Scripts\python.exe research\latency\hedge_probe.py   # 28 目标真实 API（约 1.5–3 分钟）
.\.venv\Scripts\python.exe research\latency\hedge_probe.py --render-only   # 仅由 JSON 重渲染本报告
```

- 结果 JSON：`research/latency/hedge_results.json`（rows=28，stage=`complete`，duration=88.4s）
- 报告：`research/latency/hedge_report.md`；探针：`research/latency/hedge_probe.py`
- 源码指纹：hedge.py sha256=`d17f31f18095d4d049a1b8effc21d00b49d2e03e73124b4fa9dbd82e7773aebb`；api_grounder.py sha256=`2ff74dd8d75106bca80797198be55a1af7ff0fd04d72c71b5a147c7f2926ba28`；probe sha256=`3d0bdacebf6cf2b66850208b815bcfa25754f2459e03ef6e0011cf053415bc5c`
- 占位/空值：`—` 表示无数据；`drain_timeouts`=0，`stopped_early`=False。


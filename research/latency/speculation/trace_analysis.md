# Qwen trace 定量分析（自动生成，供 report.md 引用）

- traces: 30 条，`D:\APP\deepseek\许愿池\luozi\experiments\qwen_continuous\traces`
- delta 事件总数 513（speech_stopped 前 422），字段并集: content_index, emotion, event_id, item_id, language, obfuscation, stash, text, type
- speech_stopped 前 `text` 全为空: True；`stash` 全非空: True
- 字面前缀校验：非空 `text` 事件 91/91 是最终转写前缀；`text+stash` 事件 507/513 是最终转写前缀；非前缀 6 条多为 stash 的临时改写/重复标点（如 `…数字是` → `…数字是多少`）
- 说话结束前出现可用目标: 30/30；首次有效目标即匹配最终目标: 30/30；仅 1 个不同有效猜测: 30/30
- speech 时长 p50 5.797s；speech_started→首个 delta p50 0.250s
- 目标首次可用 → speech_stopped 提前量 p50 **4.039s**（min 3.766s / max 4.344s）
- 扣掉去抖 0.18s 后预取启动提前量 p50 **3.859s**
- speech_stopped→completed p50 0.234s；speech_stopped→首个 response.text.delta p50 0.453s

| 组 | n | 目标首次可用 t (p50) | 结束前提前量 p50 [min,max] | 去抖后提前量 p50 | 首个有效猜测 |
|---|---|---|---|---|---|
| color (画面中左边的按钮…) | 15 | 2.375s | 4.312s [4.203s, 4.344s] | 4.132s | {'左边的按钮': 15} |
| num (屏幕上最大的数字…) | 15 | 2.468s | 3.828s [3.766s, 3.875s] | 3.648s | {'最大的数字': 15} |

## 预取结果在 speech_stopped 前完成的提前量（按假设的底层 grounder 耗时）

- grounder 0.8s：p50 3.059s，min 2.786s，max 3.364s（正数=说话结束前已就绪）
- grounder 1.0s：p50 2.859s，min 2.586s，max 3.164s（正数=说话结束前已就绪）
- grounder 1.5s：p50 2.359s，min 2.086s，max 2.664s（正数=说话结束前已就绪）
- grounder 2.0s：p50 1.859s，min 1.586s，max 2.164s（正数=说话结束前已就绪）

## 场景模拟（假设最终 locate 在 speech_stopped+planner_delay，画面不变）

| grounder | planner_delay | hit_rate | avg_wait | avg_saved | modes |
|---|---|---|---|---|---|
| 0.8s | 0.5s | 100% | 0.000s | 0.800s | {'immediate': 30} |
| 0.8s | 1.0s | 100% | 0.000s | 0.800s | {'immediate': 30} |
| 0.8s | 1.5s | 100% | 0.000s | 0.800s | {'immediate': 30} |
| 0.8s | 2.0s | 100% | 0.000s | 0.800s | {'immediate': 30} |
| 0.8s | 3.0s | 50% | 0.000s | 0.400s | {'expired': 15, 'immediate': 15} |
| 1.5s | 0.5s | 100% | 0.000s | 1.500s | {'immediate': 30} |
| 1.5s | 1.0s | 100% | 0.000s | 1.500s | {'immediate': 30} |
| 1.5s | 1.5s | 100% | 0.000s | 1.500s | {'immediate': 30} |
| 1.5s | 2.0s | 100% | 0.000s | 1.500s | {'immediate': 30} |
| 1.5s | 3.0s | 100% | 0.000s | 1.500s | {'immediate': 30} |
| 2.0s | 0.5s | 100% | 0.000s | 2.000s | {'immediate': 30} |
| 2.0s | 1.0s | 100% | 0.000s | 2.000s | {'immediate': 30} |
| 2.0s | 1.5s | 100% | 0.000s | 2.000s | {'immediate': 30} |
| 2.0s | 2.0s | 100% | 0.000s | 2.000s | {'immediate': 30} |
| 2.0s | 3.0s | 100% | 0.000s | 2.000s | {'immediate': 30} |

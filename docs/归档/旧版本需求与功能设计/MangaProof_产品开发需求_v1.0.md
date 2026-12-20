# MangaProof 产品需求规格
## 漫画翻译质量检查与返修标注工具

**文档版本：1.0**  
**产品名称：MangaProof**  
**定位：漫画翻译/嵌字/修图后的快速监制与返修标注工具**

---

## 1. 产品概述

MangaProof 是一款面向漫画翻译工作者、嵌字人员、修图人员和监制人员的独立桌面 QA 工具。

产品用于对翻译完成后的漫画 PSD 进行快速逐层质量检查，并通过统一的视图定位、原图/BG 闪切、键盘快捷键、问题红框、批注、任务统计和返修单，尽可能减少监制过程中重复的鼠标操作。

核心工作流：

```text
打开单个 PSD / 文件夹
        ↓
扫描 PSD
        ↓
自动恢复已有监制进度
        ↓
选择当前图层
        ↓
自动将图层视觉中心定位到视口中心
        ↓
按用户选择的比例自动缩放
        ↓
Original ↔ BG 自动闪切检查
        ↓
Enter = 通过
/ = 未通过
        ↓
问题图层添加红框与批注
        ↓
自动进入下一个未监制图层
        ↓
完成全部 PSD
        ↓
可选生成 MangaProof 返修单 PDF
```

---

# 2. 产品核心原则

## 2.1 独立于 Photoshop

MangaProof 不依赖 Adobe Photoshop，不调用任何 Photoshop API。

禁止依赖：

- UXP
- JSX
- CEP
- Photoshop 插件 API
- Photoshop viewport
- Photoshop 内部脚本接口

所有视图控制由 MangaProof 自己完成。

---

## 2.2 PSD 只读

MangaProof 不修改原始 PSD。

禁止：

- 修改图层
- 移动图层
- 改变图层属性
- 修改图层可见性并保存
- 添加 Photoshop 图层
- 向 PSD 写入批注
- 向 PSD 写入红框
- 修改 PSD 并保存回原文件

PSD 作为只读输入源。

---

## 2.3 不重新合成 PSD

这是项目的核心技术约束。

### Original 显示

Original 状态必须直接使用：

> PSD 文件自身提供的 merged/composite image。

绝不使用程序重新遍历所有图层进行合成。

程序不实现 Photoshop Renderer。

因此 v1 不负责复刻：

- Blend Mode
- Adjustment Layer
- Layer Style
- Smart Object Composite
- Mask Composite
- Clipping Composite
- Photoshop 色彩渲染
- Photoshop 完整图层合成算法

这样可以最大限度保证 Original 画面来源于 PSD 已保存的最终合成图。

---

## 2.4 所有监制信息与 PSD 隔离

以下数据全部属于 MangaProof 自己的数据：

- 通过/未通过状态
- 问题类型
- 自定义批注
- 红框位置
- 问题编号
- 当前进度
- 当前 PSD
- 当前图层
- 任务状态
- 报告设置

所有这些都不写入 PSD。

---

# 3. 技术栈

第一版正式锁定：

```text
Python
├── psd-tools
├── NumPy
└── PySide6
```

职责：

| 模块 | 技术 | 主要职责 |
|---|---|---|
| PSD Engine | psd-tools | PSD/PSB 读取、图层树、图层像素、Bounds、merged image |
| Image Processing | NumPy | Alpha 分析、视觉边界计算 |
| GUI / Viewer | PySide6 | 暗色 UI、Canvas、Overlay、Camera、Zoom、Pan |
| Task Engine | Python | 监制状态、任务保存/恢复 |
| Report Engine | 纯 Python PDF 库 | 生成 MangaProof 返修单 |

---

# 4. 文件支持

## 4.1 第一目标格式

```text
.psd
```

## 4.2 技术兼容空间

由于 psd-tools 本身具备 PSB 能力，架构需要保留未来支持：

```text
.psb
```

的空间。

---

# 5. 打开方式

MangaProof 支持两种主要入口。

## 5.1 打开单个 PSD

用户可以直接选择一个 `.psd`。

流程：

```text
选择 PSD
↓
读取 PSD
↓
检查同目录是否存在对应 MangaProof 进度文件
↓
存在 → 自动验证并恢复
不存在 → 创建新任务
```

---

## 5.2 打开文件夹

用户可以选择一个漫画文件夹。

程序扫描其中的 PSD，并按照稳定的自然排序建立文件列表。

例如：

```text
001.psd
002.psd
003.psd
10.psd
```

而不是纯字符串排序造成：

```text
001.psd
002.psd
10.psd
003.psd
```

是否递归扫描子目录作为设置项保留。

---

# 6. 打开文件夹时自动恢复进度

这是默认行为，不要求用户额外执行“加载任务”。

例如：

```text
Chapter01/
├── 001.psd
├── 002.psd
├── 003.psd
└── .mangaproof.json
```

用户执行：

> 打开文件夹

程序：

```text
扫描 PSD
↓
发现 .mangaproof.json
↓
自动验证任务与当前文件夹
↓
验证通过
↓
自动恢复监制状态
↓
恢复上次工作位置
```

用户无需手动加载进度。

---

## 6.1 单文件进度文件

单个 PSD：

```text
001.psd
001.mangaproof.json
```

重新打开 `001.psd` 时，自动寻找同目录同名进度文件。

---

## 6.2 文件夹任务进度文件

文件夹任务：

```text
Chapter01/
├── 001.psd
├── 002.psd
├── 003.psd
└── .mangaproof.json
```

`.mangaproof.json` 保存整个文件夹任务。

---

# 7. 任务恢复与文件匹配

## 7.1 不进行 PSD 结构深度解析

MangaProof **绝不通过深入解析 PSD 内部结构来判断文件是否匹配**。

不使用以下内容进行身份验证：

- 图层数量
- 图层名称
- 图层树
- Layer ID
- Bounds
- PSD 元数据
- Photoshop 版本
- 解析后的文档结构

原因：批量 PSD 深度解析成本太高，没有必要。

---

## 7.2 单个 PSD 的匹配

单文件任务采用：

```text
文件大小
+
完整 SHA-256
```

流程：

```text
大小不同
→ 直接不匹配

大小相同
→ 计算 SHA-256

Hash 相同
→ 匹配

Hash 不同
→ 不匹配
```

核心原则：

> SHA-256 不同即认为不匹配，不做任何进一步 PSD 内容比对。

---

## 7.3 文件夹任务的高性能验证

大面积 PSD 全量 Hash 会产生巨大磁盘读取压力，因此文件夹任务不能逐个完整计算 SHA-256。

保存任务时，建立少量抽样 Hash 验证集。

推荐规则：

| PSD 数量 | 完整 Hash 样本 |
|---|---:|
| 1～2 | 全部 |
| 3～9 | 2 个 |
| ≥10 | 3 个 |

样本应分散选择：

- 第一个文件
- 中间位置文件
- 最后一个文件

任务文件保存：

```text
relative_path
file_size
sha256
```

其他 PSD 只记录：

```text
relative_path
file_size
```

---

## 7.4 文件夹恢复流程

打开已有 `.mangaproof.json`：

```text
定位任务目录
↓
寻找 Hash 抽样文件
↓
检查文件大小
↓
计算抽样文件 SHA-256
↓
所有抽样 Hash 均通过？
   ├─ 否 → 文件夹不匹配
   └─ 是
        ↓
其他 PSD 只检查文件大小
        ↓
全部通过？
   ├─ 否 → 文件夹不匹配
   └─ 是 → 自动恢复任务
```

---

## 7.5 为什么其他 PSD 不做 Hash

这是有意的工程权衡。

只要：

- 2～3 个分散样本 Hash 全部正确；
- 其余任务文件都存在；
- 其余文件大小全部一致；

就认为用户打开的是原任务文件夹。

这不是取证级身份鉴定，而是：

> **以极低成本防止用户误选整套漫画目录。**

---

## 7.6 文件夹匹配失败

只要出现：

- 任意抽样 Hash 不匹配；
- 任意预期 PSD 缺失；
- 任意其他 PSD 文件大小不一致；

则：

> **认为该文件夹与任务不匹配。**

默认禁止恢复原监制状态。

不提供“忽略验证强制恢复”的危险操作。

---

## 7.7 重新选择文件/文件夹

如果原 PSD/文件夹移动：

```text
原路径不存在
↓
提示用户重新选择
```

允许重新选择。

程序会自动执行身份验证。

如果验证通过：

> 自动重新绑定到新位置并恢复进度。

---

## 7.8 错误选择必须强提醒

重新选择文件/文件夹时，界面必须明确提示：

> ⚠ 重要提醒  
> MangaProof 将尝试把当前选择的文件/文件夹重新绑定到已有监制记录。  
> 如果选择了错误的 PSD 或错误的文件夹，已有的通过/未通过状态、红框与批注可能对应到错误内容。程序会先进行文件身份验证，验证失败时不会自动恢复任务。

提示必须是醒目的 UI。

同时代码层面必须防御，不得只依靠用户确认。

---

# 8. 任务状态持久化

所有监制进度必须能够保存。

保存：

- PSD 文件列表
- PSD 身份信息
- 当前 PSD
- 当前图层
- 每个图层的状态
- Issue
- 红框
- 批注
- 任务创建时间
- 最后保存时间
- 任务格式版本

---

# 9. 自动保存

建议在以下操作后自动保存：

- Enter 标记通过
- `/` 标记未通过
- 添加问题
- 修改问题
- 删除问题
- 修改批注
- 切换 PSD
- 切换图层
- 重要任务设置修改

使用 debounce，避免每一次输入都立即进行磁盘写入。

---

## 9.1 手动保存

提供：

```text
Ctrl + S
```

强制保存当前任务。

界面显示：

```text
已保存
```

或：

```text
未保存
```

提示用户当前状态。

---

# 10. 任务文件版本

任务 JSON 必须有 schema version：

```json
{
  "schema_version": 1
}
```

未来任务结构改变时，应通过迁移机制兼容旧任务。

---

# 11. 双重导航

MangaProof 有两个层级的导航。

## 11.1 粗粒度：PSD 文件

快捷键：

```text
↑ 上一个 PSD
↓ 下一个 PSD
```

## 11.2 细粒度：图层

快捷键：

```text
← 上一个图层
→ 下一个图层
```

---

# 12. 切换图层时的统一行为

任何图层切换：

```text
停止自动对比
↓
恢复 Original
↓
切换 currentLayer
↓
自动定位
↓
自动缩放
```

切换图层不会修改 PSD 数据。

---

# 13. 切换 PSD 时的行为

切换 PSD：

```text
停止自动对比
↓
打开/切换到目标 PSD
↓
自动恢复任务中的该 PSD 状态
↓
选择上次位置或第一个未监制图层
↓
Original
↓
自动定位
↓
自动缩放
```

如果目标 PSD 全部完成：

- 默认恢复上次位置；
- 若没有有效位置，可进入该 PSD 首层。

---

# 14. 当前图层监制状态

每个可监制图层具有三种状态：

```text
UNREVIEWED
PASSED
FAILED
```

建议 UI：

```text
○ 未监制
✓ 已通过
✗ 未通过
```

统计面板使用：

- 已通过：实心圆
- 未完成：空心圆
- 未通过：醒目的红色问题状态

---

# 15. Enter：标记通过

快捷键：

```text
Enter
```

执行：

```text
当前图层 = PASSED
↓
自动跳转到下一个未监制图层
```

不是简单跳到下一个索引，而是优先寻找：

> 当前图层之后的下一个 UNREVIEWED 图层。

如果后方没有：

> 从头寻找尚未监制图层。

这样允许用户不断按 Enter 完成连续监制。

---

# 16. `/`：标记未通过

快捷键：

```text
/
```

执行：

```text
当前图层 = FAILED
↓
保留当前失败状态
↓
进入问题处理
↓
完成后跳到下一个未监制图层
```

失败状态无需强制用户填写批注才能成立。

即：

> 可以只标记 Failed，也可以进一步添加问题位置和批注。

---

# 17. 自动定位当前图层

选择图层后：

> 将当前图层的视觉中心移动到 Viewport 中心。

这里的“视觉中心”不是 Layer Bounds 的简单几何中心，而是实际视觉内容的中心。

---

# 18. 视觉边界

对于有 Alpha 的图层：

```text
alpha > threshold
```

默认：

```text
alpha > 0
```

所有满足条件的像素计算出：

```text
Visual Bounding Box
```

得到：

```text
left
top
right
bottom
```

视觉中心：

```text
center_x = (left + right) / 2
center_y = (top + bottom) / 2
```

---

## 18.1 透明图层

如果完全没有非透明像素：

- 使用 Layer Bounds 作为 fallback；
- 如果 Bounds 也无法使用，则保持当前 Camera；
- GUI 非阻塞提示。

---

# 19. Camera 系统

Viewer 自己维护：

```text
camera_x
camera_y
zoom
```

不依赖 Photoshop 坐标系。

目标：

```text
screen(layer_visual_center) == viewport_center
```

---

# 20. 图层自动显示比例

自动选中图层时，不再固定 60%。

提供选择器：

```text
20%
30%
40%
50%
60%
70%
80%
90%
```

默认：

> **60%**

---

## 20.1 比例定义

比例指：

> 当前图层视觉内容的最长边，占 Viewport 对应尺寸的目标比例。

例如：

```text
图层视觉宽 = 800
图层视觉高 = 1200
```

最长边：

```text
1200
```

用户选择：

```text
80%
```

则自动缩放到：

```text
最长边 ≈ Viewport 对应尺寸 × 80%
```

---

## 20.2 比例设置的持久化

该选项属于软件设置，保存到：

```text
settings.json
```

默认：

```json
{
  "layer_display_ratio": 0.6
}
```

---

# 21. 自动对比

提供：

```text
[ Space 自动对比 ]
```

或者两个显式按钮：

```text
[ 开始自动对比 ]
[ 关闭自动对比 ]
```

两者均可绑定快捷键。

自动对比只在两种状态之间切换：

```text
ORIGINAL
BG_ONLY
```

---

# 22. 自动对比频率

用户需求定义：

> 每秒 2 个完整循环。

因此：

```text
Original → BG-only → Original
```

一个完整周期：

```text
500 ms
```

每个状态：

```text
250 ms
```

实际状态切换：

```text
4 次/秒
```

---

# 23. 自动对比时保持 Camera 和图层

自动对比运行过程中：

- currentLayer 不变；
- Camera 不变；
- Zoom 不变；
- 不自动切换图层；
- 不重新计算视觉中心。

只有显示源变化：

```text
merged_image ↔ bg_image
```

---

# 24. BG 选择规则

优先寻找图层名称严格等于：

```text
bg
```

大小写严格匹配。

例如：

```text
bg       ✅
BG       ❌
Bg       ❌
background ❌
bg copy  ❌
```

如果没有 `bg`：

> 使用 PSD 图层结构中最底部、具有可用像素内容的背景图层。

---

# 25. BG-only 显示

如果背景是普通 Pixel Layer：

> 直接显示该图层自身像素数据。

不重新合成整个 PSD。

对于 Group 或复杂结构：

> v1 不要求复刻 Photoshop 完整合成。

核心原则仍然是：

> Original 必须直接使用 merged image，不能为了 BG-only 把整个 PSD Renderer 做出来。

---

# 26. 自动对比与图层切换

图层切换时：

```text
立即停止自动对比
↓
恢复 Original
↓
切换当前图层
↓
重新定位与缩放
```

不会出现：

```text
BG-only 状态
↓
切换图层
↓
继续闪切
```

---

# 27. 鼠标操作

Canvas 至少支持：

- 滚轮缩放
- 鼠标拖拽平移

用户手动 Pan/Zoom 后，不应自动强制恢复。

只有：

- 图层切换
- 显式重新定位

才触发自动 Camera 定位。

---

# 28. GUI 风格

默认：

> **暗色主题**

要求：

- 专业图像工作环境；
- 深灰主背景；
- 高可读性文字；
- 适度亮度层级；
- 不使用大面积纯黑；
- 选中状态明确；
- 通过/失败颜色具有语义。

建议：

```text
未监制：灰色
通过：绿色
失败：红色
警告：黄色/橙色
```

---

# 29. 主界面

建议结构：

```text
┌──────────────────────────────────────────────────────────┐
│ MangaProof                                   001.psd    │
├───────────────┬───────────────────────────┬──────────────┤
│ PSD 文件列表  │                           │ 图层列表      │
│               │                           │              │
│ ✓ 001.psd     │        PSD Canvas         │ ✓ Layer 01   │
│ ● 002.psd     │                           │ ○ Layer 02   │
│ ○ 003.psd     │                           │ ✗ Layer 03   │
│               │                           │              │
├───────────────┴───────────────────────────┴──────────────┤
│ ↑↓ PSD    ←→ 图层    Enter 通过    / 未通过    Space 对比 │
├──────────────────────────────────────────────────────────┤
│ 目标显示比例：[60% ▼]      监制进度：321 / 486          │
└──────────────────────────────────────────────────────────┘
```

所有核心按钮必须在按钮上显示对应快捷键。

---

# 30. 快捷键体系

核心默认快捷键：

| 功能 | 默认快捷键 |
|---|---|
| 上一个 PSD | `↑` |
| 下一个 PSD | `↓` |
| 上一个图层 | `←` |
| 下一个图层 | `→` |
| 当前图层通过 | `Enter` |
| 当前图层未通过 | `/` |
| 自动对比 | `Space` |
| 取消/退出当前批注操作 | `Esc` |
| 保存任务 | `Ctrl + S` |

快捷键必须支持在设置中重新绑定。

所有操作按钮都应展示当前绑定快捷键。

---

# 31. 问题红框

失败图层允许添加问题区域。

红框要求：

- 粗；
- 红色；
- 镂空；
- 中间透明；
- 不遮挡原画面；
- 不写入 PSD。

红框属于 Viewer Overlay。

---

# 32. 红框坐标

红框必须保存：

> **PSD World Coordinates**

而不是屏幕坐标。

例如：

```text
x
y
width
height
```

这样：

- Zoom；
- Pan；
- 窗口变化；
- DPI；
- 视口尺寸；

发生变化后红框仍然能正确跟随原图。

---

# 33. 一个图层允许多个问题

一个失败图层可以拥有多个 Issue：

```text
Layer 18
├── 居中错误
├── 字体选择错误
└── 背景擦除错误
```

每个 Issue 独立拥有：

- 类型
- 批注
- 红框
- 问题编号

---

# 34. 预制问题类型

至少提供：

- 居中错误
- 字体选择错误
- 字体字重错误
- 字号错误
- 文字位置错误
- 文字间距错误
- 气泡处理错误
- 原文字擦除错误
- 背景擦除错误
- 网点对齐错误
- 网点残留
- 修图瑕疵
- 漏翻
- 漏字
- 错字
- 翻译错误
- 排版错误
- 文字溢出
- 其他

---

# 35. 问题类型快捷键

预制问题必须拥有快捷键。

示例：

```text
[ 1 居中错误 ]
[ 2 字体选择错误 ]
[ 3 字体字重错误 ]
[ 4 原文字擦除错误 ]
[ 5 网点对齐错误 ]
[ 6 背景擦除错误 ]
[ 7 漏翻 ]
[ 8 漏字 ]
[ 9 错字 ]
[ 0 其他 ]
```

以上仅为默认示例。

正式实现：

> 每个问题类型的快捷键必须可配置。

---

# 36. 自定义批注

允许用户：

> 不选择预制类别，直接输入自定义问题。

例如：

```text
这里应该使用 Bold，而不是 Regular。
```

自定义批注入口也必须有快捷键。

---

# 37. 问题创建方式

支持：

### 方式 A

先选择问题类型：

```text
快捷键
↓
问题类型
↓
鼠标拖框
```

### 方式 B

先拖出红框：

```text
鼠标拖框
↓
选择问题类型
↓
添加批注
```

两种方式都应支持。

---

# 38. 失败后自动处理

按 `/`：

```text
状态 = FAILED
```

之后：

- 可以直接添加问题；
- 可以不添加问题；
- 完成问题输入后自动进入下一个未监制图层。

不会因为必须填写批注而阻塞高速监制。

---

# 39. 自动对比与问题 Overlay

自动对比运行期间：

```text
原始图像
+
已有红框
+
批注标识
```

这些 Overlay 保持存在。

Only Base Image：

```text
merged ↔ bg
```

发生变化。

---

# 40. 自动对比时禁止创建问题

建议自动对比状态下禁止创建新 Issue。

如果需要创建：

```text
Space
↓
停止自动对比
↓
创建 Issue
```

已有 Issue Overlay 正常显示。

---

# 41. 任务统计面板

需要一个可视化的任务统计区域。

统计：

## 当前 PSD

- 总图层
- 已通过
- 未通过
- 未监制

例如：

```text
001.psd

● ● ● ● ● ○ ○ ✗

已监制：6 / 8
通过：5
未通过：1
未监制：2
```

---

# 42. 文件夹总体统计

例如：

```text
Chapter01

PSD：48
总图层：486

通过：391
未通过：27
未监制：68
```

同时显示总体进度。

---

# 43. 统计面板可导航

统计列表中的：

```text
○ Layer 17
```

必须可点击。

点击后：

```text
切换 PSD
↓
切换 Layer 17
↓
Original
↓
自动定位
↓
自动缩放
```

同样，Failed 图层也可以点击跳转。

---

# 44. “下一个未监制”逻辑

Enter 或失败处理后的自动跳转，统一使用：

> `nextUnreviewedLayer()`

优先：

```text
当前图层之后
```

找不到则：

```text
从顶部继续搜索
```

直到找到下一个 `UNREVIEWED`。

整个任务完成后：

> 提示用户所有图层已经检查。

---

# 45. 返修单命名

原“QA 返修报告”改名为：

# **MangaProof 返修单**

英文：

> **MangaProof Revision Sheet**

它的定位不是普通统计报告，而是：

> **交给嵌字/修图人员执行修改的返修任务单。**

---

# 46. PDF 生成开关

报告生成不是强制行为。

提供：

```text
☑ 生成 MangaProof 返修单
```

关闭后：

> 完成监制不自动产生 PDF。

开启后：

> 可以根据任务状态生成 PDF。

---

# 47. PDF 生成库

使用纯 Python PDF 库。

PDF 生成模块必须与 GUI、任务逻辑解耦。

---

# 48. PDF 输出位置

### 单 PSD

生成到 PSD 所在目录。

例如：

```text
D:\Manga\001.psd
D:\Manga\001.pdf
```

### 文件夹任务

生成到所选文件夹：

```text
Chapter01/
├── 001.psd
├── 002.psd
└── Chapter01.pdf
```

---

# 49. PDF 文件名

用户可以自定义报告名称。

GUI：

```text
返修单名称：
[_____________________]
```

如输入：

```text
Chapter01_Final_Review
```

生成：

```text
Chapter01_Final_Review.pdf
```

如果用户输入：

```text
Chapter01_Final_Review.pdf
```

不得产生：

```text
Chapter01_Final_Review.pdf.pdf
```

---

## 49.1 默认名称

如果用户没有自定义：

### 单 PSD

使用：

> PSD 文件名去掉 `.psd` 扩展名。

例如：

```text
001.psd
→
001.pdf
```

### 文件夹

使用：

> 文件夹名称。

例如：

```text
Chapter01/
→
Chapter01.pdf
```

---

# 50. PDF 内部标题

无论文件名如何自定义，PDF 内部产品标题建议固定：

> **MangaProof 返修单**

同时显示：

- 任务名称
- 生成时间
- PSD 数量
- 总图层
- 通过
- 未通过
- 未监制

---

# 51. PDF 内容

默认主要输出：

> **未通过问题**

而不是把所有通过项全部列出。

---

## 51.1 首页

包括：

```text
MangaProof 返修单

任务：
Chapter01

生成时间：
2026-08-21

PSD：
48

图层：
486

通过：
391

未通过：
27

未监制：
68
```

---

## 51.2 PSD 总览

例如：

```text
001.psd    24/24    3 个问题
002.psd    18/22    5 个问题
003.psd    31/31    0 个问题
```

---

## 51.3 问题明细

例如：

```text
001.psd

Layer：dialogue_03

问题：
字体选择错误

批注：
这里应使用 XX Font。
```

---

# 52. PDF 红框

UI 红框由 PySide6 Overlay 绘制。

PDF 不能依赖 GUI。

PDF 应重新使用 PDF 自身的矢量矩形：

```text
PDF 页面图像
+
PDF Vector Rectangle
+
问题编号
+
批注
```

不能通过截图整个 GUI 来生成。

---

# 53. PDF 中多个问题的编号

例如某个 PSD 有多个问题：

```text
① 字体选择错误
② 原文字擦除错误
③ 居中错误
```

PDF 页面显示：

```text
┌──────①──────┐

┌──────②──────┐

┌──────③──────┐
```

正文与问题框编号一一对应。

---

# 54. 未完成时生成返修单

用户可以在未全部完成时生成。

PDF 必须明确：

```text
任务状态：未完成

已监制：391 / 486
未监制：95
```

避免误认为整批漫画已经完成 QA。

---

# 55. 程序设置文件

所有软件级设置：

```text
settings.json
```

必须放在：

> **程序所在目录**

---

# 56. 程序目录兼容

必须兼容：

## 直接运行 Python

```text
python main.py
```

程序目录：

> 入口 Python 文件所在目录。

## PyInstaller onedir

```text
MangaProof/
├── MangaProof.exe
├── settings.json
└── ...
```

程序目录：

> `.exe` 所在目录。

不能使用：

```python
os.getcwd()
```

作为程序目录。

因为当前工作目录可能由用户启动方式决定。

---

# 57. 统一程序路径服务

建议提供统一：

```python
get_app_dir()
```

所有程序级资源：

- settings.json
- logs/
- 程序级配置
- 其他程序文件

统一从此函数获得路径。

其他模块不得各自判断程序目录。

---

# 58. 任务文件与程序设置分离

最终采用三个数据层：

```text
程序级设置
└── 程序目录/settings.json

任务级数据
└── 漫画目录/.mangaproof.json
   或
   单 PSD 同名 .mangaproof.json

缓存
└── 独立 Cache
```

缓存不得成为任务恢复所必需的数据。

---

# 59. 性能要求

## PSD 解析

每个 PSD 尽量只解析一次。

禁止：

```text
每切换一次图层
→ 重新读取 PSD
→ 重新解析
```

---

## 图像缓存

至少缓存：

```text
merged_image
background_image
current_layer_image
```

已经访问过的图层可以进入 LRU Cache。

---

## 自动对比

自动对比阶段：

> 不重新读取 PSD，不重新计算 PSD，不重新生成 Composite。

只在已缓存的：

```text
merged_image
```

与：

```text
bg_image
```

之间切换显示。

---

# 60. 内存策略

不能永久保存所有巨大图层的完整 RGBA 图像。

建议：

```text
长期缓存
├── merged image
└── background image

短期缓存
└── LRU layer image cache
```

具体缓存数量根据大型 PSD 实测调整。

---

# 61. 错误处理

## PSD 无法读取

提示：

> 无法读取该 PSD 文件。

同时写入开发日志。

---

## PSD 没有 merged image

由于项目明确禁止重新合成：

> 不自行 fallback composite。

应该直接提示：

> 该 PSD 不包含可用的 merged/composite image，本程序无法提供 Original 显示。

---

## bg 不存在

使用：

> PSD 最底部符合条件的背景图层。

---

## 当前图层无有效像素

使用 Layer Bounds fallback。

---

# 62. 内部模块建议

推荐项目结构：

```text
mangaproof/
├── main.py
│
├── ui/
│   ├── main_window.py
│   ├── viewer_widget.py
│   ├── file_panel.py
│   ├── layer_panel.py
│   ├── statistics_panel.py
│   └── issue_panel.py
│
├── psd/
│   ├── loader.py
│   ├── document.py
│   ├── layer_model.py
│   └── image_cache.py
│
├── camera/
│   ├── camera.py
│   ├── centering.py
│   └── zoom.py
│
├── review/
│   ├── state.py
│   ├── issue.py
│   ├── navigator.py
│   └── persistence.py
│
├── compare/
│   └── controller.py
│
├── report/
│   ├── generator.py
│   └── templates.py
│
├── config/
│   ├── settings.py
│   └── paths.py
│
└── utils/
```

---

# 63. 数据模型

## LayerInfo

至少包含：

```python
id
name
bounds
visible
image
parent
children
layer_type
```

---

## ReviewState

```python
status:
    "unreviewed"
    "passed"
    "failed"
```

---

## Issue

```python
type
comment
rect
issue_id
```

其中 `rect` 使用 PSD World Coordinates。

---

# 64. 任务模型

任务至少包括：

```text
task_id
schema_version
task_name
task_type
source
current_file
current_layer
files[]
layers[]
issues[]
created_at
updated_at
```

文件身份记录：

```text
relative_path
file_name
size
mtime
sample_sha256 (仅抽样文件)
```

其中 `mtime` 可作为性能缓存信息，但不作为最终匹配依据。

---

# 65. 核心状态机

```text
                    ┌─────────────┐
                    │   ORIGINAL  │
                    └──────┬──────┘
                           │
                     Start Compare
                           ↓
                    ┌─────────────┐
               ┌────│   BG_ONLY   │
               │    └──────┬──────┘
               │           │
               │          250ms
               │           ↓
               └──── ORIGINAL
```

任何：

```text
←
→
↑
↓
```

导致导航时：

```text
STOP COMPARE
↓
ORIGINAL
↓
CHANGE TARGET
↓
RECENTER
↓
RESCALE
```

---

# 66. 用户完整工作流

```text
启动 MangaProof
        ↓
打开单个 PSD / 文件夹
        ↓
自动寻找进度文件
        ↓
存在？
 ┌──────┴──────┐
 否            是
 │              │
创建新任务      验证任务
 │          ┌───┴───┐
 │        通过     失败
 │          │        │
 │        恢复      阻止恢复
 └──────┬───┘
        ↓
进入待监制图层
        ↓
检查
   ┌────┴─────┐
   │          │
 Enter        /
   │          │
 通过         未通过
   │          │
   │       红框/批注
   │          │
   └────┬─────┘
        ↓
下一个未监制图层
        ↓
当前 PSD 完成
        ↓
下一个 PSD
        ↓
全部完成
        ↓
可选生成 MangaProof 返修单
```

---

# 67. v1 必须实现

### P0

- [ ] Python + PySide6 + psd-tools
- [ ] 暗色主题
- [ ] 打开单个 PSD
- [ ] 打开文件夹
- [ ] PSD 自然排序
- [ ] 自动寻找并恢复任务进度
- [ ] 任务匹配验证
- [ ] 单文件完整 SHA-256
- [ ] 文件夹 2～3 个抽样 Hash + 其他文件 Size 检查
- [ ] PSD Hash/大小不匹配时禁止错误恢复
- [ ] 双重导航
- [ ] ↑↓ 切换 PSD
- [ ] ←→ 切换图层
- [ ] Enter 通过
- [ ] `/` 未通过
- [ ] 所有按钮显示快捷键
- [ ] merged image Original
- [ ] bg-only
- [ ] 自动对比
- [ ] Space 快捷键
- [ ] 20～90% 显示比例选择
- [ ] 自动视觉中心
- [ ] 自动 Zoom
- [ ] 手动 Pan
- [ ] 手动 Zoom
- [ ] Failed 红框 Overlay
- [ ] 多红框
- [ ] 预制问题类型
- [ ] 问题快捷键
- [ ] 自定义批注
- [ ] 任务统计
- [ ] 可点击未监制项跳转
- [ ] 自动保存
- [ ] Ctrl+S
- [ ] `.mangaproof.json`
- [ ] settings.json
- [ ] 程序目录兼容 Python / PyInstaller onedir
- [ ] MangaProof 返修单
- [ ] PDF 可选生成
- [ ] PDF 自定义名称
- [ ] PDF 默认名称规则
- [ ] PDF 红框
- [ ] PDF 问题编号

---

# 68. P1 建议实现

- [ ] 最近打开任务
- [ ] 任务恢复详情窗口
- [ ] Hash 验证进度 UI
- [ ] 更细致的缓存策略
- [ ] 批注模板管理
- [ ] 自定义问题类别
- [ ] 报告模板定制
- [ ] 更完整的键盘操作
- [ ] 缩略图
- [ ] 当前问题数量提示
- [ ] Failed 快速导航
- [ ] 任务完成提示
- [ ] 断点续检优化

---

# 69. P2 后续扩展（先不要写代码）

- [ ] 多人协作
- [ ] 监制人员信息

---

# 70. 最终产品定义

MangaProof 的核心不是成为 Photoshop 替代品，而是成为：

> **漫画翻译后期的高速 QA/监制工作台。**

它通过：

```text
PSD merged image
+
图层快速定位
+
可配置显示比例
+
Original/BG 闪切
+
键盘驱动工作流
+
Pass/Fail
+
红框
+
批注
+
任务断点恢复
+
进度统计
+
MangaProof 返修单
```

构成完整的：

> **检查 → 标记 → 统计 → 恢复 → 返修**

闭环。

最重要的技术边界始终保持：

```text
不控制 Photoshop
不修改 PSD
不重新合成 Original
不通过 PSD 深度解析做文件身份验证
```

从而使整个程序的核心能力都处于 MangaProof 自己完全可控的代码和数据范围内。

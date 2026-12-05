# 工作区文件夹删除不生效 — 逆向与修复记录

目标：`Minis Pro 1.8.0 (build 60)`，`Payload/Minis.app/Minis`
（arm64 Mach-O，image base `0x100000000`，主二进制 md5 `ddf78b51daa76f3dea59343d284766d5`）。

现象：文件浏览器里长按/滑动删除**文件**正常；删除**文件夹**时列表不刷新、也不报错/只闪一下，
看起来“删除没有生效”。重新进目录（或重启 App）后文件夹其实可能已经不在磁盘上。

---

## 1. 先定位删除入口

`__objc_classname` 里有 `_TtC5Minis20FileBrowserViewModel`，但它是纯 Swift 类（`baseMethods == NULL`），
所以方法名不在 ObjC 方法表里。改用字符串交叉引用：

- `"Refusing to delete the non-empty folder %@…"`（本地化 key）落在 `__cstring:0x102A8C280`，
  引用点在 `0x100140114`（`0x10013FC14` 的函数内）——这是“非空文件夹只允许在 /var/mobile 下递归删除”的
  **拒绝提示构造器**，在本构建里已经是死代码（全二进制无 `bl`/函数指针引用），不是本次问题的主因。
- 真正的删除按钮闭包：`0x100128C38`（SwiftUI Button action）。

`0x100128C38` 关键片段：

```
100128d44  ldr  x8, [x21, #0x30]
100128d48  mov  x0, x27            ; state
100128d4c  mov  w1, #1             ; new value = true
100128d50  mov  x2, x24
100128d54  blr  x8                 ; get-and-set(busy)
100128d58  cmp  w0, #1             ; 旧值已经是 1 ?
100128d5c  b.ne 0x100128d7c        ; 否 -> 正常删除
100128d60  ...                     ; 是 -> 只打日志
100128d78  b    0x100128e6c        ; 直接返回（不删、不刷新）
```

这就是第一个缺陷：**busy 标志置位后，正常路径里没有任何地方把它清 0**
（函数尾部两次状态写入都是 `w1 = 1`），于是同一 FileBrowser 视图里第一次删除之后，
后续每次点击都走 `0x100128d78` 的提前返回 —— 用户看到的就是“点删除毫无反应”。

同一函数 `0x100128dec` 调用真正的删除闭包：

```
100128de8  mov  x0, x23
100128dec  bl   0x10013cb5c        ; delete(item)
```

## 2. 删除闭包 `0x10013CB5C`

```
10013cc38  bl   URL.path
10013cc3c  cmp  x0, #0x2f ; "/"          ; 不允许删根
...
10013cc94  bl   <metadata field offset>
10013cc9c  ldrsw x8,[x0,#0x20]
10013cca0  ldrb  w8,[x26,x8]             ; item.isDirectory
10013cca4  cmp  w8, #1
10013cca8  b.ne 0x10013ccf0              ; 文件：跳过“预删除”
10013ccac  ...
10013ccbc  bl   URL.resolvingSymlinksInPath()
10013ccc8  bl   0x1001ffa98              ; 第 1 次删除（错误被丢弃）
10013cccc  cbz  x21, 0x10013ccdc
10013ccd0  bl   swift_errorRelease       ; <-- 错误被静默吞掉
...
10013ccf0  ...                           ; 计算 target = dirURL + name
10013cd74  bl   URL.path
10013cd94  bl   -[NSFileManager fileExistsAtPath:]
10013cda4  cbz  w20, 0x10013ce60        ; 目标不存在 -> “另一条删除”
10013cda8  mov  x0, x25
10013cdac  bl   0x1001ffa98              ; 第 2 次删除（目标存在时）
10013cdb4  cbnz x21, 0x10013ce74        ; 有错 -> 错误分支
10013cdb8  ...                           ; 成功收尾：云删除入队 + 日志 + 刷新列表
10013ce60  ...
10013ce6c  bl   0x1001ffa98              ; 第 2 次删除（目标不存在时）
10013ce70  cbz  x21, 0x10013cdb8        ; 没报错 -> 成功收尾
10013ce74  ...                           ; 错误分支：写 errorMessage/showError，
                                          ;   不写云删除队列、不刷新列表
```

`0x1001FFA98` 是真正的删除执行体：

```
1001ffacc  bl   0x1002016a8            ; 是否需要用 NSFileCoordinator（外挂/文件提供器域）
   true   -> coordinateWritingItemAtURL:options:error:byAccessor:
   false  -> -[NSFileManager defaultManager] + removeItemAtURL:error:
```

`removeItemAtURL:` 对目录本身就是**递归删除**，所以“删不掉目录”并不是 API 能力问题。

### 于是文件夹删除的真实路径是

1. `isDirectory == 1` → 先对 `resolvingSymlinksInPath(item.url)` 删一次：
   **目录连同内容已经被删掉了**，错误被丢弃；
2. 回到公共路径，`fileExistsAtPath(target)` 自然是 `false`；
3. 走 `0x10013CE60` 分支再删一次 → `removeItemAtURL:` 返回
   `NSCocoaErrorDomain 4 (NSFileNoSuchFileError / ENOENT)`；
4. `0x10013CE70` 判定“有错误” → 跳 `0x10013CE74` 错误分支：
   写 `errorMessage`/`showError`、**跳过云删除入队和列表刷新**。

结果：磁盘上文件夹已经删了，但列表还是旧的、也没有任何可见的成功反馈，
用户感知就是“删除不生效”。文件（`isDirectory == 0`）不经过第 1 步，只删一次，
`fileExists` 为真、删除成功、正常收尾，所以文件删除完全正常 —— 与现象吻合。

## 3. 补丁

### 关于 `0x100128D5C` 的 busy 守卫（**不要动**）

`0x100128C38` 开头有一次 get-and-set + `cmp w0,#1; b.ne` 的判断，曾误判为
“标志永不清零，第二次点击无效”，并把 `b.ne` 改成 `b` 强行放行。实测这样做会闪退：

```
Exception Type: EXC_BAD_ACCESS (SIGSEGV)
KERN_INVALID_ADDRESS at 0x000001006001d8b0 (possible pointer authentication failure)
0  libobjc.A.dylib          objc_msgSend + 172
1  libswiftCore.dylib       String._bridgeToObjectiveCImpl() + 92
2  libswiftFoundation.dylib URL.appendingPathComponent(_:) + 52
3  Minis                    0x10013CD64      <- 删除闭包里 appendingPathComponent 的返回点
4  Minis                    0x100128DF0      <- 0x100128DEC `bl 0x10013CB5C` 的返回点
5  Minis                    0x100B87D8
6  SwiftUI                  PlatformItemList.Item.alertAction
```

栈帧 3 在补丁点 `0x10013CE70` **之前**，说明崩溃不是 P 引起的：是 G 把一次本应被挡住的调用
放进了删除闭包，此时 `item` 已经被释放，`item+0x18` 的 name `String` 指向已回收内存，
桥接成 `NSString` 时 `objc_msgSend` 拿到被破坏的类指针 → PAC 失败。

判决依据：该状态在函数尾部（`0x100128DF8` 的 `[x21,#0x38]` 调用与 `0x100128E48` 的
`State.wrappedValue.set`）会被还原，是正常的重入/生命周期保护，不是 bug。
所以最终补丁**只保留 P**。

### P — “目标已不存在”按成功收尾（`0x10013CE70`）

```diff
- 10013ce70: 55 fa ff b4   cbz  x21, 0x10013cdb8
+ 10013ce70: d2 ff ff 17   b    0x10013cdb8
```

注意这里**不是**把错误分支整个删掉：真正的错误（权限、占用、协调失败）仍从
`0x10013CDB4` 的 `cbnz x21` 进入 `0x10013CE74`。只有“文件/文件夹在目标路径上已经不存在”
这一种情况（也就是第 1 步预删除成功后的必然结果）被当作成功，
从而照常执行 **云删除入队 + 日志 + 刷新列表**。

### 为什么不用别的改法

- 直接把 `isDirectory` 的预删除整段跳过（`0x10013CCA8` 改成无条件跳 `0x10013CCF0`）：
  对**符号链接目录**（挂载点、分享进来的目录）就只会删链接、不删内容，语义变差。
- 把错误分支改成刷新：错误分支不写云删除队列，云端会残留记录。
- 钩住 `NSFileManager`：需要注入 dylib + 签名，TrollStore 外的安装方式更麻烦。

## 3.2 真正的第一道门：SwiftUI 先清状态（cave A/B）

只打 P / D1 / D2 时，日志里**完全没有** `[SessionFileTracker] FileBrowser delete`,
也没有任何 realfs 事件——删除动作在入口就返回了，磁盘一个字节都没动。

用探针确认（本次迭代临时把 `0x100128D5C` 改成 `bl` 到一段只写 stderr 的代码）：

```
[12:49:49] D1
```

`D1` 表示 `cmp w0,#1` 的 w0 == 1。这个 w0 来自
`VWT[0x30] = getEnumTagSinglePayload(buffer, 1, T)`，即：**动作执行时待删除项是 nil**。

原因：确认框是用 `.alert(item: $pending)` 弹的。iOS 15 的 SwiftUI 在用户点“删除”后，
会**先把 binding 置 nil，再调用按钮的 action**。action 里读 `State.wrappedValue`
得到 nil，代码走 bail 分支销毁值后直接返回——所以“点删除毫无反应”。

### A：弹窗构造时把 item 缓存起来

确认框标题要显示 `Delete "zz-delete-test"?`、副标题要算 `0 字节 · This action cannot be undone.`
说明**构造时 item 还在**。构造点：

```
10011ffe8  mov  x8, x21
10011ffec  ldr  x0, [x19, #0x150]
10011fff0  bl   State.wrappedValue
100120008  cmp  w0, #1
10012000c  b.ne 0x100120038          ; 非 nil 才继续
100120038  ...  复制 item 到 x23
100120068  mov  x0, x23              ; ← 改成 bl caveA
10012006c  bl   0x10013f258          ; 生成 “0 字节 · This action cannot be undone.”
```

cave A（`0x10013A148`，原为 0 调用者的死函数，可安全覆盖）：

```
ldr  x8,[x19,#0x188]        ; metadata
ldur x9,[x8,#-8]            ; VWT
ldr  x9,[x9,#0x10]          ; initializeWithCopy（会 retain 内部 String）
adrp x0,BUF ; add x0,x0,#0x10
mov  x1,x23                 ; 源 item
mov  x2,x8                  ; metadata
blr  x9
adrp x8,BUF ; mov w9,#1 ; str w9,[x8]   ; 标记“缓存有效”
mov  x0,x23                 ; 补回被替换的指令
ret
```

`BUF = 0x107219000`，取自 `__DATA` 段末尾未被任何 section 覆盖的 zero-fill 空隙
（`__noptrbss` 结束于 `0x107218660`，段结束于 `0x10721c000`），可写。

### B：nil 时从缓存回填

`0x100128D5C`（原 `b.ne`）改成 `bl caveB`：

```
cmp  w0,#1
b.ne .body                  ; 非 nil → 原删除流程
ldr  w9,[BUF] ; cbz w9,.bail ; 没有缓存 → 原 bail
ldr  x9,[x21,#0x10]          ; initializeWithCopy
mov  x0,x27                  ; 目标缓冲
add  x1,BUF,#0x10            ; 缓存 item
mov  x2,x24                  ; metadata
blr  x9
b    .body                   ; 继续删除
.bail:   → 0x100128D60
.body:   → 0x100128D7C
```

这样“确认 → 真删 → 云删除入队 → 刷新列表”整条链路才真正跑通。

## 3.1 输入指纹（确认补丁点没打错版本）

| 形态 | 大小 | md5 | 说明 |
|---|---|---|---|
| `Minis-unsigned.ipa` 内 | 75,781,664 | `76514e5152f668c4e4ee8b537e45072d` | 官方未签名主二进制，无 `LC_CODE_SIGNATURE` |
| 加 ldid 签名后 | 76,375,328 | `ddf78b51daa76f3dea59343d284766d5` | 差 632,404 字节 = 签名 blob |

两者 `__text` 段地址/大小完全一致（`0x100004000` / `43,665,820`），
两条补丁签名在文件中的偏移也一致（`0x128d5c` / `0x13ce70`），
说明“本地分析的二进制”就是官方 build 60 的代码。

## 4. 复核方法

```sh
python3 tools/patch_minis.py --input Minis-unsigned.ipa --output fixed.ipa
python3 tools/verify_patch.py fixed.ipa
```

`verify_patch.py` 会：

1. 校验 IPA 结构与 CRC；
2. 取出主二进制，确认两处补丁字与期望一致、其余字节与官方 build 60 相同（除签名 blob）；
3. 打印两条指令的 `llvm-objdump` 反汇编（`b 0x100128d7c` / `b 0x10013cdb8`）。


## 5. 分享面板「更多」崩溃（已知限制）

崩溃栈（与 app 自身代码无关，全在系统库）：

```
0  ???                                  0x0
1  CoreImage   CI::GLContext::GLContext(...)                     + 548
3  CoreImage   +[CIContext(Internal) internalContextWithEAGLContext:options:]
5  MobileIcons +[CIContext(IconServicesAdditions) _MI_sharedIconCompositorContext]_block_invoke
9  MobileIcons _LICGImageCreateCoreImageLanczosScaled
11 MobileIcons ___createApplicationIconFromImage_block_invoke
14 MobileIcons LICreateIconForImage
15 UIKitCore   -[UIImage _applicationIconImageForFormat:precomposed:idiom:scale:]
17 ShareSheet  -[UIAirDropActivity _activitySettingsImage]
18 ShareSheet  __52-[_UIActivityUserDefaultsViewController viewDidLoad]_block_invoke
Kernel Triage: VM - pmap_enter failed with resource shortage
```

即：分享面板的「编辑操作」列表要给 AirDrop 画图标 → UIKit 去取 app 图标 →
MobileIcons 用 CoreImage 缩放 → iOS 15.4.1 上创建 GL 上下文失败（内核 pmap 资源不足）→ `0x0`。

排查过的方向：

| 尝试 | 结果 |
|---|---|
| bundle 只有 `AppIcon60x60@2x.png`（120×120），补 `AppIcon60x60@3x.png`（180×180） | **仍崩**，系统依旧走 `Assets.car`/缩放 |
| 检查 `Assets.car`、`Info.plist` 的 `CFBundleIconFiles` / `CFBundleIconName` | 资源与官方一致 |
| 内存 | 崩溃前 `footprint≈100MB`、`sys free≈1.4GB`、`pressure=normal`，不是普通内存压力 |

结论：这是 **iOS 15.4.1 + MobileIcons/CoreImage + 本机 pmap 资源** 的系统层问题，
和删除补丁无关（早期的 `05.txt` 在与删除补丁无关的版本上就是同一个栈）。

### 最终采用的规避（补丁 S）

在 `main`（`0x10017D658`）入口插入 `bl 0x10013A1C4`，跳板保存 `x29/x30` 与 `x0-x9`，
然后：

```
dlsym(RTLD_DEFAULT, "sel_registerName")
objc_getClass("UIAirDropActivity")            ; 取不到 → 跳过
sel_registerName("_activitySettingsImage")
class_getInstanceMethod(cls, sel)              ; 没有该方法 → 跳过
method_setImplementation(method, _imp_icon)    ; 换成下面的实现
```

`_imp_icon` 不再返回 nil，而是**转调系统自己的 `_activityImage`**
（主分享面板用的那枚蓝色 AirDrop 图标，不会走 `_applicationIconImageForFormat`）：

```
img = [self _activityImage]                    ; 系统原生 AirDrop 图标
cg  = img.CGImage
return [img.class imageWithCGImage:cg scale:6.0 orientation:0]
```

`scale:6.0` 是量出来的：`_activityImage` 原图约 176px，列表里其他 activity 图标约 29pt，
176/29 ≈ 6.07，取 6.0 后约 29.3pt，与「信息 / 邮件 / Filza」视觉齐平。

> 踩坑 1：第一版跳板忘了保存 `x30`，`bl` 会覆盖 main 的返回地址，装上必在启动时崩。
> 现在跳板开头 `stp x29,x30,[sp,#-0x10]!`、结尾 `ldp` 恢复后才重放原指令。
> 踩坑 2：先试过返回 nil（图标空白）和手绘 PNG（用户不接受），最后发现 `_activityImage`
> 就是系统原生图标；直接返回它时尺寸约 60pt 偏大，才加了 `imageWithCGImage:scale:6.0`。


## 6. 致命教训：cave 选址（2026-12-05）

### 症状

导出面板第一次空白、第二次 `SIGBUS` 跳进 `MALLOC_NANO`（返回地址低 32 位恒为 `0x1d80`），
分享面板「更多」也崩 —— 与删除补丁完全无关的 UI 全崩。

### 根因

最初把 cave 放在 `0x10013A148`（124 B）与 `0x10013A1C4`（447 B），依据是
“`0 callers` + 0 个 8 字节指针引用 = 死代码”。**这个判断是错的。**

那四段其实是 `UIViewControllerRepresentable` 的默认实现：

| 地址 | 身份 |
|---|---|
| `0x10013A148` | `makeCoordinator` |
| `0x10013A288` | `_makeView(view:inputs:)` |
| `0x10013A2F0` | `_makeViewList(view:inputs:)` |
| `0x10013A358` | `body` |

Swift **witness 表**和 ObjC method list 用 **int32 相对偏移**引用函数，`bl` 扫描和
chained-fixup 指针扫描都看不到。用“把每个 4 字节按 int32 解释、`base+rel == target`”
一查，四个函数各有 1 处 `__const` 相对引用，全部命中。

《文档选择器 / 导出面板》就是 `UIViewControllerRepresentable`，所以覆盖这几个函数后：
`makeCoordinator` 坏 → 面板建不起来（空白）；`_makeView`/`_makeViewList`/`body` 坏 →
第二次更新跳到垃圾地址（SIGBUS）。

### 安全的 cave 选址法

1. 找**连续相同填充指令**（`0xD4200020` = `brk #1`），跳过 `d4200020` 短段；
2. 校验区域内**没有任何函数入口**（LC_FUNCTION_STARTS）；
3. 校验**没有任何 int32 相对引用**指向该区域（witness / objc / 其它）；
4. 校验前一条指令是 `ret` / `br` / 不返回的 `bl`（不能 fallthrough 进填充区）；
5. 迁移 cave 时，`adrp` / `b` / `bcond` / `cbz` **全部按新基址重算**，
   内部标签的目标要加 `new - old` 位移。

最终采用：

| cave | 地址 | 大小 | 容器 |
|---|---|---|---|
| 删除缓存/回填 | `0x10061F708` | 124 B | 252 B（`0x10061F708-0x10061F804`）|
| AirDrop swizzle | `0x1015E468C` | 345 B | 352 B（`0x1015E468C-0x1015E47EC`）|

### 第二个教训：scratch 内存必须分开

两段 cave 最初都写 `0x107219000`：cave1 用 `+0x10` 存待删除项副本，cave2 用 `+0x10`
存 `drawInRect:` 选择器。删过文件后再打开「更多」，cave2 把对象指针当 SEL 用 →
`___forwarding___` → `_platform_strlen` 崩。

现在 cave1 用 `0x107219000`，cave2 用 `0x10721B000`（同一零填充尾，段止 `0x10721C000`）。

### 第三个教训：SEL 不是函数

`_imp_icon` 里曾写成 `blr x1`（x1 = `sel_registerName` 返回的 SEL），
直接跳到 `__OBJC_RO` 里的字符串上执行 → `SIGBUS`。
必须 `objc_msgSend(self, sel)`。

### 当前已知限制：「导出」首次打开面板空白

**结论：原版 bug，与本补丁无关。** 用零补丁包（仅 ldid 重签，`__text` 与官方 build-60 逐字节 0 差异）
实测首次导出同样空白。

#### 证据链

1. 导出**不走** `UIDocumentPickerViewController`：三处 `initForExportingURLs:` 调用点
   （`0x1007BE76C` / `0x1011B513C` / `0x101517EDC`）上的探针在整个导出流程中**一次都没触发**。
   那三处只在「保存到文件」时使用。
2. 从 `__swift5_types`（`0x102eb32d4`，size `0x26bc`）解析出真实类型结构：

   ```
   ExportPreviewSheet @0x102b994ac (struct) 字段：
       fileURL, previewURL, summary,
       _presentationMode, _showShareSheet, _showFilePicker, _copied,
       _previewText, _fileSize, _isLoadingPreview, previewLimit
   DocumentExportView @0x102b8744c: fileURL, _shareRelayPresentation
   DocumentExportPicker @0x102b9942c
   TextFilePreview @0x102b875a8: url, item, _loadState(loading/loaded/failed/rendered)
   ```

   `_isLoadingPreview` / `previewURL` / `_previewText` 就是“空白”的开关。
3. 推断：首次呈现时异步生成预览副本尚未完成 → 加载落空 → `_isLoadingPreview` 变回 false 但
   `_previewText`/`previewURL` 仍为 nil → body 渲染为空。第二次打开时副本/结果已缓存 → 正常。

#### 为什么没有继续修

该二进制**不含 app 自身类型的 mangled 名**（只有协议 conformance 的 `$s7SwiftUI...P` 与
`__swift5_reflstr` 里的明文名），写入 `_isLoadingPreview` 的代码是 **SwiftUI body 闭包内部的
内联代码**，没有函数边界、没有符号、没有字符串锚点可循。盲改需要多轮真机试错，
而前两次盲改已经造成过 UI 崩溃（witness 表覆盖、SEL 当函数指针）。

#### 规避

- 面板空白时**关掉再点一次**导出即可；
- 或先导出任意一个小文件“热身”，之后所有导出都正常。

#### 解出的附加信息

`__swift5_types` 枚举出的相关类型（kind 17 = struct / 16 = class）：

| 类型 | 描述符 |
|---|---|
| `FileBrowserViewModel` | `0x102b86ef4` (class) |
| `FileBrowserView` | `0x102b87314` |
| `FileBrowserRow` | `0x102b8747c` |
| `FilePreviewSheet` | `0x102b87424` |
| `QuickLookPreview` | `0x102b87578` |
| `DocumentExportView` | `0x102b8744c` |
| `ExportSummary` | `0x102b99484` |
| `ExportPreviewSheet` | `0x102b994ac` |
| `DocumentExportPicker` | `0x102b9942c` |

字段描述符解析法：`desc + 16 + fieldDescriptorRel` 得字段描述符；
`+0` mangledType(i32 rel)、`+4` superclass、`+8` kind(u16)、`+10` fieldRecordSize(u16)、
`+12` numFields(u32)，记录从 `+16` 起每条 12 字节
（`flags u32 | mangledType i32 rel | fieldName i32 rel`）。

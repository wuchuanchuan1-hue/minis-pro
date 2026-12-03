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

### G — 去掉永不清零的 busy 守卫（`0x100128D5C`）

```diff
- 100128d5c: 54 00 01 01   b.ne 0x100128d7c
+ 100128d5c: 08 00 00 14   b    0x100128d7c
```

删除是用户显式触发、且 `removeItem` 天然幂等（目标不存在时由 P 补丁按成功处理），
去掉这个“一次性”短路不会带来副作用；尾部仍会把状态写回，UI 逻辑不受影响。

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

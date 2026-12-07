# libadb（內嵌版）

來源：https://github.com/MuntashirAkon/libadb-android （commit c849886，3.1.1），授權 Apache-2.0（見 LICENSE-Apache-2.0）。

修改：
- `AdbConnection.open()`：原本用 `stream.wait()` 等對方回 OKAY，對方回得太快（例如同一網段延遲很低）時通知會漏掉，造成永遠卡住；改成迴圈等待「已收到 OKAY 或已關閉」。
- 對方回 OKAY 後立刻關閉（指令沒有輸出）時，不再誤判成「開啟被拒絕」。
- `AdbStream.read()`：對方先送完資料並關閉（CLSE）、但資料還沒讀完時，讀完最後一段後會永遠等待；改成看到「對方已關閉」就結束並回傳 -1。
- `AdbConnection`: stream local ids start at a random value instead of 1, so stale packets left in the USB pipe
  from an earlier session (e.g. a `CLSE` for stream 1) are not taken as a rejection of a new stream.
- `AdbConnection.getBanner()`: the device's CNXN banner, used to tell system / recovery / sideload mode apart.
- `AbsAdbConnectionManager`: `getAdbConnection()`, `isConnected()` and `openStream()` no longer take the manager lock (it is held for the whole of `connect()`/`pair()`), so the UI thread never blocks and several streams can be opened concurrently; stream ids are allocated atomically.

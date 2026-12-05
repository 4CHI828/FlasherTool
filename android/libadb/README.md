# libadb（內嵌版）

來源：https://github.com/MuntashirAkon/libadb-android （commit c849886，3.1.1），授權 Apache-2.0（見 LICENSE-Apache-2.0）。

修改：
- `AdbConnection.open()`：原本用 `stream.wait()` 等對方回 OKAY，對方回得太快（例如同一網段延遲很低）時通知會漏掉，造成永遠卡住；改成迴圈等待「已收到 OKAY 或已關閉」。
- 對方回 OKAY 後立刻關閉（指令沒有輸出）時，不再誤判成「開啟被拒絕」。

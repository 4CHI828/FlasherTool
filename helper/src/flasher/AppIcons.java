package flasher;

import android.content.Context;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.drawable.Drawable;
import android.util.Base64;

import java.io.ByteArrayOutputStream;
import java.io.PrintStream;
import java.util.ArrayList;
import java.util.List;

/**
 * 刷機小幫手的手機端小程式：輸出 App 圖示（PNG，Base64）。
 *
 * 用法（不需要 Root）：
 *   adb shell CLASSPATH=/data/local/tmp/flasher_helper.jar app_process / flasher.AppIcons [邊長像素] [套件名稱...]
 *
 * 沒指定套件名稱就輸出全部 App。輸出（UTF-8，每個 App 一行，Tab 分隔）：
 *   FLASHER_ICONS  版本  數量
 *   套件名稱  版本代碼  PNG 的 Base64
 *   FLASHER_END
 */
public final class AppIcons {
    public static final String VERSION = "1";

    private AppIcons() {
    }

    public static void main(String[] args) throws Exception {
        PrintStream out = new PrintStream(System.out, false, "UTF-8");
        int size = 48;
        List<String> only = new ArrayList<>();
        for (int i = 0; i < args.length; i++) {
            if (i == 0) {
                try {
                    size = Math.max(16, Math.min(192, Integer.parseInt(args[0])));
                    continue;
                } catch (NumberFormatException ignored) {
                    // 第一個參數不是數字就當成套件名稱
                }
            }
            only.add(args[i]);
        }
        Context ctx = AppLister.systemContextPublic();
        PackageManager pm = ctx.getPackageManager();
        List<PackageInfo> list = pm.getInstalledPackages(0);
        List<PackageInfo> todo = new ArrayList<>();
        for (PackageInfo p : list) {
            if (only.isEmpty() || only.contains(p.packageName)) {
                todo.add(p);
            }
        }
        out.println("FLASHER_ICONS\t" + VERSION + "\t" + todo.size());
        Bitmap bmp = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888);
        Canvas canvas = new Canvas(bmp);
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        for (PackageInfo p : todo) {
            try {
                ApplicationInfo ai = p.applicationInfo;
                if (ai == null) {
                    continue;
                }
                Drawable d = ai.loadIcon(pm);
                if (d == null) {
                    continue;
                }
                bmp.eraseColor(0);
                d.setBounds(0, 0, size, size);
                d.draw(canvas);
                buf.reset();
                bmp.compress(Bitmap.CompressFormat.PNG, 100, buf);
                @SuppressWarnings("deprecation")
                long code = android.os.Build.VERSION.SDK_INT >= 28 ? p.getLongVersionCode() : p.versionCode;
                out.println(p.packageName + "\t" + code + "\t" + Base64.encodeToString(buf.toByteArray(), Base64.NO_WRAP));
            } catch (Throwable ignored) {
                // 讀不到圖示就略過這個 App
            }
        }
        out.println("FLASHER_END");
        out.flush();
        System.exit(0);
    }
}

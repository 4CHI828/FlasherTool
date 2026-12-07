package flasher;

import android.content.Context;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Looper;

import java.io.File;
import java.io.PrintStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.List;

/**
 * 刷機小幫手的手機端小程式：列出所有 App 的名稱、版本、大小、安裝日期。
 *
 * 用法（不需要 Root）：
 *   adb push flasher_helper.jar /data/local/tmp/
 *   adb shell CLASSPATH=/data/local/tmp/flasher_helper.jar app_process / flasher.AppLister
 *
 * 輸出（UTF-8，每個 App 一行，欄位以 Tab 分隔）：
 *   套件名稱  名稱  版本名稱  版本代碼  系統App(1/0)  已啟用(1/0)  首次安裝(ms)  最後更新(ms)  APK大小(bytes)
 */
public final class AppLister {
    public static final String VERSION = "1";

    private AppLister() {
    }

    public static void main(String[] args) throws Exception {
        PrintStream out = new PrintStream(System.out, false, "UTF-8");
        Context ctx = systemContext();
        PackageManager pm = ctx.getPackageManager();
        List<PackageInfo> list = pm.getInstalledPackages(0);
        out.println("FLASHER_APPS\t" + VERSION + "\t" + list.size());
        for (PackageInfo p : list) {
            try {
                ApplicationInfo ai = p.applicationInfo;
                String label = p.packageName;
                boolean system = false;
                boolean enabled = true;
                long size = 0;
                if (ai != null) {
                    try {
                        CharSequence cs = ai.loadLabel(pm);
                        if (cs != null && cs.length() > 0) {
                            label = cs.toString();
                        }
                    } catch (Throwable ignored) {
                        // 讀不到名稱就用套件名稱
                    }
                    system = (ai.flags & (ApplicationInfo.FLAG_SYSTEM | ApplicationInfo.FLAG_UPDATED_SYSTEM_APP)) != 0;
                    enabled = ai.enabled;
                    size = fileSize(ai.sourceDir);
                    if (ai.splitSourceDirs != null) {
                        for (String s : ai.splitSourceDirs) {
                            size += fileSize(s);
                        }
                    }
                }
                long code = Build.VERSION.SDK_INT >= 28 ? p.getLongVersionCode() : p.versionCode;
                out.println(clean(p.packageName) + "\t" + clean(label) + "\t" + clean(p.versionName) + "\t" + code
                        + "\t" + (system ? 1 : 0) + "\t" + (enabled ? 1 : 0) + "\t" + p.firstInstallTime
                        + "\t" + p.lastUpdateTime + "\t" + size);
            } catch (Throwable t) {
                out.println(clean(p.packageName) + "\t" + clean(p.packageName) + "\t\t0\t0\t1\t0\t0\t0");
            }
        }
        out.println("FLASHER_END");
        out.flush();
        // 有些系統服務會留下非 daemon 執行緒，直接結束
        System.exit(0);
    }

    private static long fileSize(String path) {
        if (path == null) {
            return 0;
        }
        try {
            return new File(path).length();
        } catch (Throwable t) {
            return 0;
        }
    }

    private static String clean(String s) {
        if (s == null) {
            return "";
        }
        return s.replace('\t', ' ').replace('\n', ' ').replace('\r', ' ').trim();
    }

    /** 給同一個 jar 裡的其他小程式用 */
    static Context systemContextPublic() throws Exception {
        return systemContext();
    }

    /** 取得系統 Context：跟 scrcpy 一樣建立 ActivityThread，不需要任何權限 */
    private static Context systemContext() throws Exception {
        if (Looper.getMainLooper() == null) {
            Looper.prepareMainLooper();
        }
        Class<?> atClass = Class.forName("android.app.ActivityThread");
        Object thread;
        try {
            Constructor<?> c = atClass.getDeclaredConstructor();
            c.setAccessible(true);
            thread = c.newInstance();
            Field cur = atClass.getDeclaredField("sCurrentActivityThread");
            cur.setAccessible(true);
            cur.set(null, thread);
        } catch (Throwable t) {
            Method systemMain = atClass.getDeclaredMethod("systemMain");
            thread = systemMain.invoke(null);
        }
        Method getSystemContext = atClass.getDeclaredMethod("getSystemContext");
        getSystemContext.setAccessible(true);
        return (Context) getSystemContext.invoke(thread);
    }
}

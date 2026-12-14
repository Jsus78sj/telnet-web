package com.telnetweb.app;

import android.app.Activity;
import android.content.ContentValues;
import android.content.Intent;
import android.content.res.AssetManager;
import android.net.Uri;
import android.os.Bundle;
import android.provider.MediaStore;
import android.util.Log;
import android.webkit.URLUtil;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URL;

/**
 * Hosts the Flask app (running through Chaquopy) and shows it in a WebView.
 */
public class MainActivity extends Activity {

    private static final String TAG = "TelnetWeb";
    private static final int PORT = 8765;
    private static final String HOME_URL = "http://127.0.0.1:" + PORT + "/";

    private static final Object LOCK = new Object();
    private static boolean serverStarted = false;
    private static volatile String serverError = null;

    private WebView web;
    private volatile boolean destroyed = false;
    private boolean clearHistoryOnce = true;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        web = new WebView(this);
        setContentView(web);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri u = request.getUrl();
                String host = u.getHost();
                if ("127.0.0.1".equals(host) || "localhost".equals(host)) {
                    return false;
                }
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, u));
                } catch (Exception e) {
                    Log.w(TAG, "cannot open " + u, e);
                }
                return true;
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                // drop the "loading…" page from history so Back leaves the app
                if (clearHistoryOnce && url != null && url.startsWith(HOME_URL)) {
                    clearHistoryOnce = false;
                    view.clearHistory();
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame()) {
                    showMessage("تعذّر فتح الواجهة", "أغلق التطبيق وافتحه من جديد.");
                }
            }
        });

        web.setDownloadListener((url, userAgent, contentDisposition, mimeType, contentLength) ->
                new Thread(() -> saveDownload(url, contentDisposition, mimeType), "download").start());

        showMessage("جاري التشغيل…", "يتم تجهيز الخادم داخل التطبيق، لحظات.");
        startServer();
        waitAndLoad();
    }

    // ───────────────────────────── server ─────────────────────────────

    private void startServer() {
        synchronized (LOCK) {
            if (serverStarted) {
                return;
            }
            serverStarted = true;
            serverError = null;
        }
        final android.content.Context app = getApplicationContext();
        new Thread(() -> {
            try {
                if (!Python.isStarted()) {
                    Python.start(new AndroidPlatform(app));
                }
                File webDir = new File(app.getFilesDir(), "web");
                deleteRecursively(webDir);
                copyAssets(app.getAssets(), "web", webDir);
                File dataDir = new File(app.getFilesDir(), "data");

                Python py = Python.getInstance();
                // blocks while the server runs
                py.getModule("android_entry").callAttr(
                        "start", webDir.getAbsolutePath(), dataDir.getAbsolutePath(), PORT);
            } catch (Throwable t) {
                Log.e(TAG, "server failed", t);
                serverError = String.valueOf(t);
            } finally {
                synchronized (LOCK) {
                    serverStarted = false;
                }
            }
        }, "py-server").start();
    }

    private void waitAndLoad() {
        new Thread(() -> {
            long deadline = System.currentTimeMillis() + 90_000;
            while (!destroyed && System.currentTimeMillis() < deadline) {
                if (serverError != null) {
                    final String err = serverError;
                    runOnUiThread(() -> showMessage("فشل تشغيل الخادم", err));
                    return;
                }
                if (isPortOpen()) {
                    runOnUiThread(() -> {
                        if (!destroyed) {
                            web.loadUrl(HOME_URL);
                        }
                    });
                    return;
                }
                try {
                    Thread.sleep(300);
                } catch (InterruptedException e) {
                    return;
                }
            }
            if (!destroyed) {
                runOnUiThread(() -> showMessage("انتهت المهلة", "لم يبدأ الخادم. أغلق التطبيق وافتحه من جديد."));
            }
        }, "wait-server").start();
    }

    private boolean isPortOpen() {
        try (Socket sock = new Socket()) {
            sock.connect(new InetSocketAddress("127.0.0.1", PORT), 200);
            return true;
        } catch (IOException e) {
            return false;
        }
    }

    // ───────────────────────────── downloads ─────────────────────────────

    private void saveDownload(String url, String contentDisposition, String mimeType) {
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(url).openConnection();
            conn.setConnectTimeout(10_000);
            conn.setReadTimeout(60_000);
            if (conn.getResponseCode() != 200) {
                throw new IOException("HTTP " + conn.getResponseCode());
            }
            String mime = (mimeType == null || mimeType.isEmpty()) ? "application/zip" : mimeType;
            String name = URLUtil.guessFileName(url, contentDisposition, mime);

            ContentValues v = new ContentValues();
            v.put(MediaStore.Downloads.DISPLAY_NAME, name);
            v.put(MediaStore.Downloads.MIME_TYPE, mime);
            v.put(MediaStore.Downloads.RELATIVE_PATH, "Download");
            Uri uri = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v);
            if (uri == null) {
                throw new IOException("cannot create file in Downloads");
            }
            try (InputStream in = conn.getInputStream();
                 OutputStream out = getContentResolver().openOutputStream(uri)) {
                if (out == null) {
                    throw new IOException("cannot open output stream");
                }
                byte[] buf = new byte[64 * 1024];
                int n;
                while ((n = in.read(buf)) > 0) {
                    out.write(buf, 0, n);
                }
            }
            toast("تم الحفظ في مجلد التنزيلات: " + name);
        } catch (Exception e) {
            Log.e(TAG, "download failed", e);
            toast("فشل التحميل: " + e.getMessage());
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    private void toast(final String msg) {
        runOnUiThread(() -> Toast.makeText(this, msg, Toast.LENGTH_LONG).show());
    }

    // ───────────────────────────── helpers ─────────────────────────────

    private void showMessage(String title, String body) {
        String html = "<html dir='rtl'><head><meta name='viewport' content='width=device-width,initial-scale=1'></head>"
                + "<body style='font-family:sans-serif;background:#f4f6f8;color:#101828;"
                + "display:flex;flex-direction:column;align-items:center;justify-content:center;"
                + "height:90vh;text-align:center;padding:24px'>"
                + "<h2>" + escape(title) + "</h2><p style='color:#667085'>" + escape(body) + "</p></body></html>";
        web.loadDataWithBaseURL(null, html, "text/html", "UTF-8", null);
    }

    private static String escape(String s) {
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;");
    }

    private static void copyAssets(AssetManager am, String assetPath, File dest) throws IOException {
        String[] children = am.list(assetPath);
        if (children != null && children.length > 0) {
            if (!dest.exists() && !dest.mkdirs()) {
                throw new IOException("cannot create " + dest);
            }
            for (String child : children) {
                copyAssets(am, assetPath + "/" + child, new File(dest, child));
            }
        } else {
            File parent = dest.getParentFile();
            if (parent != null && !parent.exists() && !parent.mkdirs()) {
                throw new IOException("cannot create " + parent);
            }
            try (InputStream in = am.open(assetPath);
                 FileOutputStream out = new FileOutputStream(dest)) {
                byte[] buf = new byte[32 * 1024];
                int n;
                while ((n = in.read(buf)) > 0) {
                    out.write(buf, 0, n);
                }
            }
        }
    }

    private static void deleteRecursively(File f) {
        if (f == null || !f.exists()) {
            return;
        }
        File[] kids = f.listFiles();
        if (kids != null) {
            for (File k : kids) {
                deleteRecursively(k);
            }
        }
        //noinspection ResultOfMethodCallIgnored
        f.delete();
    }

    @Override
    public void onBackPressed() {
        if (web != null && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        destroyed = true;
        if (web != null) {
            web.destroy();
        }
        super.onDestroy();
    }
}

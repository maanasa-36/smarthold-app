package com.smarthold.app;

import android.Manifest;
import android.app.Activity;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashSet;

/**
 * SmartHold owner app.
 * - Shows the SmartHold dashboard from the laptop server (Flask) inside the app.
 * - Reads the phone's real GPS location and sends it to the server (/api/phone_gps),
 *   so every card payment is compared with where the owner's phone actually is.
 */
public class MainActivity extends Activity implements LocationListener {

    private static final String SETUP = "file:///android_asset/setup.html";
    private static final String OFFLINE = "file:///android_asset/offline.html";

    private WebView web;
    private SharedPreferences prefs;
    private LocationManager lm;
    private final Handler ui = new Handler(Looper.getMainLooper());
    private boolean askedPermission = false;
    private boolean listening = false;
    private volatile String status = "Location not shared yet";
    private volatile String city = "";

    // Small floating chip added on top of the dashboard: shows who this phone belongs to + its city.
    private static final String CHIP_JS =
        "(function(){if(!window.SmartHoldApp)return;var d=document.getElementById('shapp');" +
        "if(!d){d=document.createElement('div');d.id='shapp';" +
        "d.style.cssText='position:fixed;left:12px;bottom:78px;z-index:20;background:#0f172a;color:#fff;" +
        "padding:8px 13px;border-radius:99px;font:600 12px Segoe UI,system-ui,sans-serif;" +
        "box-shadow:0 6px 18px rgba(0,0,0,.25);max-width:70%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis';" +
        "d.onclick=function(){SmartHoldApp.openSetup()};document.body.appendChild(d);" +
        "window.shUpdateChip=function(){try{var c=JSON.parse(SmartHoldApp.getConfig());" +
        "d.textContent='\\uD83D\\uDCCD '+c.holder+' \\u00B7 '+(c.city||c.status)}catch(e){}};" +
        "setInterval(window.shUpdateChip,5000);}window.shUpdateChip();})();";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setStatusBarColor(0xFF0F172A);
        prefs = getSharedPreferences("smarthold", MODE_PRIVATE);
        lm = (LocationManager) getSystemService(LOCATION_SERVICE);

        web = new WebView(this);
        setContentView(web);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(true);
        web.addJavascriptInterface(new Bridge(), "SmartHoldApp");
        web.setWebChromeClient(new WebChromeClient());
        web.setWebViewClient(new WebViewClient() {
            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) view.loadUrl(OFFLINE);
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                if (url != null && url.startsWith("http")) view.evaluateJavascript(CHIP_JS, null);
            }
        });

        if (server().isEmpty() || holder().isEmpty()) web.loadUrl(SETUP);
        else web.loadUrl(server());
    }

    private String server() { return prefs.getString("server", ""); }

    private String holder() { return prefs.getString("holder", ""); }

    static String normalise(String u) {
        u = u == null ? "" : u.trim();
        while (u.endsWith("/")) u = u.substring(0, u.length() - 1);
        if (u.isEmpty()) return u;
        if (!u.startsWith("http://") && !u.startsWith("https://")) u = "http://" + u;
        String host = u.substring(u.indexOf("://") + 3);
        if (!host.contains(":")) u = u + ":5000";
        return u;
    }

    // ------------------------------------------------------------------ location
    private boolean hasLocationPermission() {
        return checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
            || checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    private void startLocation() {
        if (listening || server().isEmpty() || holder().isEmpty()) return;
        if (!hasLocationPermission()) {
            if (!askedPermission) {
                askedPermission = true;
                requestPermissions(new String[]{
                    Manifest.permission.ACCESS_FINE_LOCATION,
                    Manifest.permission.ACCESS_COARSE_LOCATION}, 7);
            } else {
                status = "Location permission off";
            }
            return;
        }
        boolean any = false;
        for (String p : new String[]{LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER}) {
            try {
                if (lm.isProviderEnabled(p)) {
                    lm.requestLocationUpdates(p, 30000, 50, this);
                    any = true;
                    Location last = lm.getLastKnownLocation(p);
                    if (last != null) onLocationChanged(last);
                }
            } catch (SecurityException | IllegalArgumentException e) {
                // provider not allowed with the permission given (e.g. only approximate location)
            }
        }
        listening = any;
        if (!any) status = "Turn on Location in phone settings";
    }

    private void stopLocation() {
        try { lm.removeUpdates(this); } catch (Exception ignored) { }
        listening = false;
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        super.onRequestPermissionsResult(code, perms, results);
        if (hasLocationPermission()) startLocation();
        else status = "Location permission off";
    }

    @Override
    public void onLocationChanged(Location loc) {
        final double lat = loc.getLatitude(), lon = loc.getLongitude();
        final String srv = server(), who = holder();
        new Thread(() -> {
            try {
                JSONObject body = new JSONObject();
                body.put("holder", who);
                body.put("lat", lat);
                body.put("lon", lon);
                JSONObject r = new JSONObject(http(srv + "/api/phone_gps", body.toString()));
                city = r.optString("city", "");
                status = r.optBoolean("ok") ? "Phone near " + city : "Server has no cardholder '" + who + "'";
                if (!r.optBoolean("ok")) city = "";
            } catch (Exception e) {
                status = "Server not reachable";
                city = "";
            }
            ui.post(() -> web.evaluateJavascript("window.shUpdateChip&&shUpdateChip()", null));
        }).start();
    }

    // Older Android versions (8-10) still call these, so they must exist.
    @Override public void onStatusChanged(String provider, int st, Bundle extras) { }
    @Override public void onProviderEnabled(String provider) { }
    @Override public void onProviderDisabled(String provider) { }

    @Override
    protected void onResume() {
        super.onResume();
        startLocation();
    }

    @Override
    protected void onPause() {
        super.onPause();
        stopLocation();
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) web.goBack();
        else super.onBackPressed();
    }

    // ------------------------------------------------------------------ HTTP
    static String http(String url, String json) throws IOException {
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(5000);
        c.setReadTimeout(8000);
        try {
            if (json != null) {
                c.setRequestMethod("POST");
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json");
                try (OutputStream o = c.getOutputStream()) {
                    o.write(json.getBytes(StandardCharsets.UTF_8));
                }
            }
            InputStream in = c.getResponseCode() < 400 ? c.getInputStream() : c.getErrorStream();
            if (in == null) throw new IOException("HTTP " + c.getResponseCode());
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            in.close();
            return out.toString("UTF-8");
        } finally {
            c.disconnect();
        }
    }

    // ------------------------------------------------------- bridge used by the pages
    class Bridge {
        @JavascriptInterface
        public String getConfig() {
            try {
                JSONObject o = new JSONObject();
                o.put("server", server());
                o.put("holder", holder());
                o.put("status", status);
                o.put("city", city);
                return o.toString();
            } catch (Exception e) {
                return "{}";
            }
        }

        /** Checks the server address and returns the cardholder names it knows. */
        @JavascriptInterface
        public String test(String address) {
            JSONObject o = new JSONObject();
            try {
                String u = normalise(address);
                JSONObject st = new JSONObject(http(u + "/api/state", null));
                JSONArray cards = st.getJSONArray("cards");
                LinkedHashSet<String> names = new LinkedHashSet<>();
                for (int i = 0; i < cards.length(); i++) names.add(cards.getJSONObject(i).getString("holder"));
                o.put("ok", true);
                o.put("server", u);
                o.put("holders", new JSONArray(names));
            } catch (Exception e) {
                try {
                    o.put("ok", false);
                    o.put("error", e.getClass().getSimpleName() + ": " + e.getMessage());
                } catch (Exception ignored) { }
            }
            return o.toString();
        }

        @JavascriptInterface
        public void save(String address, String who) {
            prefs.edit().putString("server", normalise(address)).putString("holder", who.trim()).apply();
            ui.post(() -> {
                stopLocation();
                askedPermission = false;
                status = "Finding your location...";
                city = "";
                web.loadUrl(server());
                startLocation();
            });
        }

        @JavascriptInterface
        public void openSetup() { ui.post(() -> web.loadUrl(SETUP)); }

        @JavascriptInterface
        public void retry() {
            ui.post(() -> {
                if (server().isEmpty()) web.loadUrl(SETUP);
                else web.loadUrl(server());
            });
        }
    }
}

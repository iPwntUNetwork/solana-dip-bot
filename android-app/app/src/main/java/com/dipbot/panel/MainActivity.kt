package com.dipbot.panel

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.view.Menu
import android.view.MenuItem
import android.view.View
import android.webkit.CookieManager
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.biometric.BiometricManager
import androidx.biometric.BiometricPrompt
import androidx.core.content.ContextCompat
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout

/**
 * Biometric-gated WebView that views the DipBot panel.
 * Security properties:
 *  - server URL + credentials live in EncryptedSharedPreferences (Android Keystore)
 *  - biometric / device-PIN required on cold start + after 2 min in background
 *  - sends the exact required User-Agent so the server's UA gate lets it in
 *  - auto-login only ever fires on the exact saved host (no credential leaks)
 */
class MainActivity : AppCompatActivity() {

    companion object {
        // Must match REQUIRE_USER_AGENT on the server (.env). Exact string.
        const val PANEL_UA = "Mozilla/5.0 PradaGangMafia"
        const val PREFS = "dipbot_secure"
        const val KEY_URL = "server_url"
        const val KEY_USER = "username"
        const val KEY_PASS = "password"
        const val RELOCK_MS = 2 * 60 * 1000L
    }

    private lateinit var webView: WebView
    private lateinit var swipe: SwipeRefreshLayout
    private lateinit var errorBox: View
    private lateinit var errorText: TextView
    private var authed = false
    private var bgAt: Long = 0

    private fun prefs() = EncryptedSharedPreferences.create(
        this,
        PREFS,
        MasterKey.Builder(this).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
        EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
        EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
    )

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        webView = findViewById(R.id.webview)
        swipe = findViewById(R.id.swipe)
        errorBox = findViewById(R.id.error_box)
        errorText = findViewById(R.id.error_text)
        findViewById<Button>(R.id.retry_btn).setOnClickListener {
            errorBox.visibility = View.GONE
            webView.reload()
        }
        swipe.setOnRefreshListener { webView.reload() }
        webView.visibility = View.GONE

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.visibility == View.VISIBLE && webView.canGoBack()) {
                    webView.goBack()
                } else {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                }
            }
        })

        if (prefs().getString(KEY_URL, "").isNullOrEmpty()) {
            startActivity(Intent(this, SetupActivity::class.java))
        }
        gate()
    }

    override fun onStart() {
        super.onStart()
        if (authed && bgAt > 0 && System.currentTimeMillis() - bgAt > RELOCK_MS) {
            authed = false
            webView.visibility = View.GONE
            gate()
        }
    }

    override fun onStop() {
        super.onStop()
        if (authed) bgAt = System.currentTimeMillis()
    }

    override fun onResume() {
        super.onResume()
        // Coming back from first-run setup with a fresh URL.
        if (authed && webView.url == null && !prefs().getString(KEY_URL, "").isNullOrEmpty()) {
            initWeb()
        }
    }

    // ---------------- biometric gate ----------------
    private fun gate() {
        val mgr = BiometricManager.from(this)
        val can = mgr.canAuthenticate(
            BiometricManager.Authenticators.BIOMETRIC_WEAK or
                BiometricManager.Authenticators.DEVICE_CREDENTIAL
        )
        if (can != BiometricManager.BIOMETRIC_SUCCESS) {
            Toast.makeText(
                this,
                "No screen lock set — set a PIN/biometric for real protection",
                Toast.LENGTH_LONG
            ).show()
            authed = true
            if (!prefs().getString(KEY_URL, "").isNullOrEmpty()) initWeb()
            return
        }
        val prompt = BiometricPrompt(
            this, ContextCompat.getMainExecutor(this),
            object : BiometricPrompt.AuthenticationCallback() {
                override fun onAuthenticationSucceeded(
                    result: BiometricPrompt.AuthenticationResult
                ) {
                    authed = true
                    if (!prefs().getString(KEY_URL, "").isNullOrEmpty()) initWeb()
                }

                override fun onAuthenticationError(code: Int, msg: CharSequence) {
                    finish()
                }
            }
        )
        // NOTE: no negative button — it's forbidden when DEVICE_CREDENTIAL is allowed.
        val info = BiometricPrompt.PromptInfo.Builder()
            .setTitle("Unlock MafiaBOT")
            .setSubtitle("Authenticate to view your trading panel")
            .setAllowedAuthenticators(
                BiometricManager.Authenticators.BIOMETRIC_WEAK or
                    BiometricManager.Authenticators.DEVICE_CREDENTIAL
            )
            .build()
        prompt.authenticate(info)
    }

    // ---------------- webview ----------------
    private fun initWeb() {
        if (webView.url != null) {
            webView.visibility = View.VISIBLE
            return
        }
        webView.settings.javaScriptEnabled = true
        webView.settings.domStorageEnabled = true
        webView.settings.userAgentString = PANEL_UA
        CookieManager.getInstance().setAcceptCookie(true)
        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(
                v: WebView, req: WebResourceRequest
            ): Boolean = false // stay inside the app

            override fun onPageFinished(v: WebView, url: String) {
                super.onPageFinished(v, url)
                swipe.isRefreshing = false
                errorBox.visibility = View.GONE
                maybeAutoLogin(url)
            }

            override fun onReceivedError(
                v: WebView, req: WebResourceRequest, err: WebResourceError
            ) {
                if (req.isForMainFrame) {
                    swipe.isRefreshing = false
                    errorText.text =
                        "Can't reach the panel: ${err.description}\nCheck the server is up and the URL in Settings is right."
                    errorBox.visibility = View.VISIBLE
                }
            }
        }
        webView.loadUrl(prefs().getString(KEY_URL, "")!!)
        webView.visibility = View.VISIBLE
    }

    private fun maybeAutoLogin(url: String) {
        if (!url.contains("/login")) return
        val p = prefs()
        val savedHost = hostOf(p.getString(KEY_URL, ""))
        val curHost = hostOf(url)
        if (savedHost == null || savedHost != curHost) return // never leak creds elsewhere
        val u = p.getString(KEY_USER, "") ?: ""
        val pw = p.getString(KEY_PASS, "") ?: ""
        if (u.isEmpty() || pw.isEmpty()) return
        val js = "(function(){var u=document.querySelector('input[name=username]');" +
            "var q=document.querySelector('input[name=password]');" +
            "var f=document.querySelector('form');" +
            "if(u&&q&&f){u.value=${jsStr(u)};q.value=${jsStr(pw)};f.submit();}})();"
        webView.evaluateJavascript(js, null)
    }

    private fun hostOf(url: String?): String? {
        return try {
            if (url.isNullOrEmpty()) null else Uri.parse(url).host
        } catch (e: Exception) {
            null
        }
    }

    private fun jsStr(s: String): String =
        "'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"

    // ---------------- menu ----------------
    override fun onCreateOptionsMenu(m: Menu): Boolean {
        m.add(0, 1, 0, "Settings").setShowAsAction(MenuItem.SHOW_AS_ACTION_NEVER)
        m.add(0, 2, 0, "Log out").setShowAsAction(MenuItem.SHOW_AS_ACTION_NEVER)
        return true
    }

    override fun onOptionsItemSelected(i: MenuItem): Boolean {
        return when (i.itemId) {
            1 -> {
                startActivity(Intent(this, SetupActivity::class.java))
                true
            }
            2 -> {
                doLogout()
                true
            }
            else -> super.onOptionsItemSelected(i)
        }
    }

    private fun doLogout() {
        CookieManager.getInstance().removeAllCookies {
            val base = (prefs().getString(KEY_URL, "") ?: "").trimEnd('/')
            if (base.isNotEmpty()) webView.loadUrl("$base/logout")
        }
    }
}

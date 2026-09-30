package com.dipbot.panel

import android.os.Bundle
import android.widget.Button
import android.widget.EditText
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

/** First-run + settings screen. Everything is stored encrypted. */
class SetupActivity : AppCompatActivity() {

    private fun prefs() = EncryptedSharedPreferences.create(
        this,
        MainActivity.PREFS,
        MasterKey.Builder(this).setKeyScheme(MasterKey.KeyScheme.AES256_GCM).build(),
        EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
        EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
    )

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_setup)
        supportActionBar?.title = "Panel Settings"

        val urlBox = findViewById<EditText>(R.id.setup_url)
        val userBox = findViewById<EditText>(R.id.setup_user)
        val passBox = findViewById<EditText>(R.id.setup_pass)

        val p = prefs()
        urlBox.setText(p.getString(MainActivity.KEY_URL, ""))
        userBox.setText(p.getString(MainActivity.KEY_USER, ""))
        passBox.setText(p.getString(MainActivity.KEY_PASS, ""))

        findViewById<Button>(R.id.setup_save).setOnClickListener {
            val url = urlBox.text.toString().trim().trimEnd('/')
            val user = userBox.text.toString().trim()
            val pass = passBox.text.toString()
            if (!url.startsWith("http://") && !url.startsWith("https://")) {
                Toast.makeText(this, "URL must start with http:// or https://", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            if (user.isEmpty() || pass.isEmpty()) {
                Toast.makeText(this, "Username + password required (from server .env)", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            p.edit()
                .putString(MainActivity.KEY_URL, url)
                .putString(MainActivity.KEY_USER, user)
                .putString(MainActivity.KEY_PASS, pass)
                .apply()
            Toast.makeText(this, "Saved securely on this device", Toast.LENGTH_SHORT).show()
            finish()
        }
    }
}

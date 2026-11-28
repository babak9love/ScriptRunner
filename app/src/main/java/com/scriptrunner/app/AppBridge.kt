package com.scriptrunner.app

import android.content.ClipboardManager
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.webkit.JavascriptInterface
import android.webkit.WebView
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

/**
 * Functions a page can call as window.ScriptRunnerApp.* (only inside this app).
 * A web page cannot read the phone's clipboard images, the app can.
 */
class AppBridge(private val context: Context, private val webView: WebView) {
    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()

    /**
     * Sends the image currently on the phone's clipboard, unchanged, to [origin]/image
     * (the script on the PC). The result comes back through window.onAppImage(ok, message).
     */
    @JavascriptInterface
    fun pasteImage(origin: String, paste: Boolean) {
        main.post {
            val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            val clip = try { cm.primaryClip } catch (_: Exception) { null }
            val uri = clip?.takeIf { it.itemCount > 0 }?.getItemAt(0)?.uri
            if (clip == null || uri == null) {
                reply(false, "There is no image in the phone clipboard. Copy an image first.")
                return@post
            }
            val declared = clip.description.getMimeType(0)
            io.execute {
                try {
                    val mime = context.contentResolver.getType(uri) ?: declared ?: ""
                    if (!mime.startsWith("image/")) {
                        reply(false, "The phone clipboard does not hold an image.")
                        return@execute
                    }
                    val data = context.contentResolver.openInputStream(uri)?.use { it.readBytes() }
                    if (data == null || data.isEmpty()) {
                        reply(false, "Could not read the image.")
                        return@execute
                    }
                    val base = origin.trimEnd('/')
                    if (!base.startsWith("http://") && !base.startsWith("https://")) {
                        reply(false, "Bad address.")
                        return@execute
                    }
                    val c = URL("$base/image?paste=${if (paste) 1 else 0}")
                        .openConnection() as HttpURLConnection
                    c.requestMethod = "POST"
                    c.doOutput = true
                    c.connectTimeout = 3000
                    c.readTimeout = 120000
                    c.setRequestProperty("Content-Type", mime)
                    c.setFixedLengthStreamingMode(data.size)
                    c.outputStream.use { it.write(data) }
                    val code = c.responseCode
                    if (code in 200..299) {
                        reply(true, if (paste) "Image pasted on the PC" else "Image is in the PC clipboard")
                    } else {
                        val err = c.errorStream?.bufferedReader()?.use { it.readText() } ?: code.toString()
                        reply(false, "Could not send the image: " + err.take(200))
                    }
                    c.disconnect()
                } catch (e: Exception) {
                    reply(false, "Could not send the image: " + (e.message ?: "error"))
                }
            }
        }
    }

    private fun reply(ok: Boolean, msg: String) {
        main.post {
            webView.evaluateJavascript(
                "window.onAppImage&&window.onAppImage($ok,${JSONObject.quote(msg)})", null
            )
        }
    }
}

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
            android.widget.Toast.makeText(context, "Reading the phone clipboard\u2026", android.widget.Toast.LENGTH_SHORT).show()
            val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            val clip = try { cm.primaryClip } catch (_: Exception) { null }
            val uri = clip?.takeIf { it.itemCount > 0 }?.getItemAt(0)?.uri
            if (clip == null || uri == null) {
                reply(false, "There is no image in the phone clipboard. Copy an image first.")
                return@post
            }
            val declared = if (clip.description.mimeTypeCount > 0) clip.description.getMimeType(0) else null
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
                        val mode = c.inputStream.bufferedReader().use { it.readText() }.trim()
                        reply(
                            true,
                            if (mode == "file") "Sent as a file (too large to paste as a picture). Paste it in a chat app or Explorer, not Paint."
                            else if (paste) "Image pasted on the PC" else "Image is in the PC clipboard"
                        )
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

    /** Pastes the text on the phone's clipboard onto the PC (the script sets its clipboard and presses Ctrl+V). */
    @JavascriptInterface
    fun pasteText(origin: String) {
        main.post {
            val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            val clip = try { cm.primaryClip } catch (_: Exception) { null }
            val isText = clip != null && clip.itemCount > 0 &&
                (clip.description.hasMimeType(android.content.ClipDescription.MIMETYPE_TEXT_PLAIN) ||
                    clip.description.hasMimeType(android.content.ClipDescription.MIMETYPE_TEXT_HTML))
            val text = if (isText) clip!!.getItemAt(0).coerceToText(context)?.toString() else null
            if (text.isNullOrEmpty()) {
                reply(false, "There is no text in the phone clipboard.")
                return@post
            }
            io.execute {
                try {
                    val base = origin.trimEnd('/')
                    if (!base.startsWith("http://") && !base.startsWith("https://")) {
                        reply(false, "Bad address.")
                        return@execute
                    }
                    val body = JSONObject().put("text", text).toString().toByteArray(Charsets.UTF_8)
                    val c = URL("$base/paste").openConnection() as HttpURLConnection
                    c.requestMethod = "POST"
                    c.doOutput = true
                    c.connectTimeout = 3000
                    c.readTimeout = 15000
                    c.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                    c.setFixedLengthStreamingMode(body.size)
                    c.outputStream.use { it.write(body) }
                    val code = c.responseCode
                    if (code in 200..299) reply(true, "Pasted on the PC")
                    else reply(false, "Could not paste (error $code)")
                    c.disconnect()
                } catch (e: Exception) {
                    reply(false, "Could not paste: " + (e.message ?: "error"))
                }
            }
        }
    }

    /** Saves an image from the PC page into the phone's gallery (Pictures/PhoneKeyboard). */
    @JavascriptInterface
    fun saveImage(url: String, name: String) {
        io.execute {
            try {
                if (android.os.Build.VERSION.SDK_INT < 29) {
                    reply(false, "Saving needs Android 10 or newer.")
                    return@execute
                }
                val data = download(url)
                val values = android.content.ContentValues().apply {
                    put(android.provider.MediaStore.Images.Media.DISPLAY_NAME, name)
                    put(android.provider.MediaStore.Images.Media.MIME_TYPE, "image/png")
                    put(android.provider.MediaStore.Images.Media.RELATIVE_PATH, "Pictures/PhoneKeyboard")
                    put(android.provider.MediaStore.Images.Media.IS_PENDING, 1)
                }
                val cr = context.contentResolver
                val uri = cr.insert(android.provider.MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values)
                if (uri == null) {
                    reply(false, "Could not create the file.")
                    return@execute
                }
                cr.openOutputStream(uri)?.use { it.write(data) }
                values.clear()
                values.put(android.provider.MediaStore.Images.Media.IS_PENDING, 0)
                cr.update(uri, values, null, null)
                reply(true, "Saved in Pictures/PhoneKeyboard")
            } catch (e: Exception) {
                reply(false, "Could not save: " + (e.message ?: "error"))
            }
        }
    }

    /**
     * Saves any file from the PC page (window.ScriptRunnerApp.saveFile(url, name)) into
     * the phone's Downloads folder, using the system download manager (shows progress
     * and a notification). The result comes back through window.onAppImage(ok, message).
     */
    @JavascriptInterface
    fun saveFile(url: String, name: String) {
        main.post {
            try {
                if (!url.startsWith("http://") && !url.startsWith("https://")) {
                    reply(false, "Bad address.")
                    return@post
                }
                val safeName = name.replace(Regex("[\\\\/:*?\"<>|\\x00]"), "_").ifBlank { "file" }
                val req = android.app.DownloadManager.Request(android.net.Uri.parse(url))
                    .setTitle(safeName)
                    .setDescription("PhoneKeyboard")
                    .setNotificationVisibility(
                        android.app.DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                if (android.os.Build.VERSION.SDK_INT >= 29) {
                    // Android 10+: public Downloads folder, no storage permission needed
                    req.setDestinationInExternalPublicDir(
                        android.os.Environment.DIRECTORY_DOWNLOADS, safeName)
                } else {
                    // Older Android: app's own Downloads folder (no permission needed)
                    req.setDestinationInExternalFilesDir(
                        context, android.os.Environment.DIRECTORY_DOWNLOADS, safeName)
                }
                val dm = context.getSystemService(Context.DOWNLOAD_SERVICE) as android.app.DownloadManager
                dm.enqueue(req)
                reply(true, "Download started: $safeName (see Downloads)")
            } catch (e: Exception) {
                reply(false, "Could not save: " + (e.message ?: "error"))
            }
        }
    }

    /** Puts an image from the PC page on the phone's clipboard. */
    @JavascriptInterface
    fun copyImage(url: String) {
        io.execute {
            try {
                val data = download(url)
                val dir = java.io.File(context.cacheDir, "clip").apply { mkdirs() }
                dir.listFiles()?.forEach { it.delete() }
                val file = java.io.File(dir, "image_${System.currentTimeMillis()}.png")
                file.writeBytes(data)
                val uri = android.net.Uri.parse("content://${ImageProvider.AUTHORITY}/${file.name}")
                main.post {
                    try {
                        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                        cm.setPrimaryClip(android.content.ClipData.newUri(context.contentResolver, "PC image", uri))
                        reply(true, "Image copied to the phone clipboard")
                    } catch (e: Exception) {
                        reply(false, "Could not copy: " + (e.message ?: "error"))
                    }
                }
            } catch (e: Exception) {
                reply(false, "Could not copy: " + (e.message ?: "error"))
            }
        }
    }

    private fun download(url: String): ByteArray {
        if (!url.startsWith("http://") && !url.startsWith("https://")) {
            throw IllegalArgumentException("Bad address")
        }
        val c = URL(url).openConnection() as HttpURLConnection
        c.connectTimeout = 3000
        c.readTimeout = 60000
        try {
            if (c.responseCode !in 200..299) throw java.io.IOException("HTTP ${c.responseCode}")
            return c.inputStream.use { it.readBytes() }
        } finally {
            c.disconnect()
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

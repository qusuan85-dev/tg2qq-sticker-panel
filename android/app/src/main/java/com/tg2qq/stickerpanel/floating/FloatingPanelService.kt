package com.tg2qq.stickerpanel.floating

import android.app.Notification
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.IBinder
import android.text.Editable
import android.text.TextWatcher
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.core.content.FileProvider
import com.tg2qq.stickerpanel.App
import com.tg2qq.stickerpanel.R
import com.tg2qq.stickerpanel.data.VaultItem
import com.tg2qq.stickerpanel.data.VaultManifest
import com.tg2qq.stickerpanel.data.VaultPack
import com.tg2qq.stickerpanel.data.VaultRepository
import com.tg2qq.stickerpanel.util.Prefs

/**
 * 悬浮表情面板服务：贴边半透明悬浮球 → 点击展开磨砂面板 → 单击表情写入剪贴板。
 *
 * 关键：面板默认 FLAG_NOT_FOCUSABLE（不影响微信/QQ 打字）；单击表情时**瞬时移除**
 * 该标志拿到窗口焦点写剪贴板，随后立即恢复并收起。
 */
class FloatingPanelService : Service() {

    private lateinit var wm: WindowManager
    private lateinit var repo: VaultRepository
    private lateinit var prefs: Prefs
    private var manifest: VaultManifest = VaultManifest()

    private var ballView: View? = null
    private var ballLp: WindowManager.LayoutParams? = null
    private var panelView: View? = null
    private var panelLp: WindowManager.LayoutParams? = null
    private var itemsRow: LinearLayout? = null
    private var focused = false

    override fun onCreate() {
        super.onCreate()
        repo = VaultRepository(this)
        prefs = Prefs(this)
        manifest = repo.load()
        wm = getSystemService(WINDOW_SERVICE) as WindowManager
        startAsForeground()
        showBall()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int = START_STICKY

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        runCatching { ballView?.let { wm.removeView(it) } }
        runCatching { panelView?.let { wm.removeView(it) } }
        ballView = null; panelView = null
        super.onDestroy()
    }

    // ------------------------------------------------------------------ //
    private fun startAsForeground() {
        val notif: Notification = Notification.Builder(this, App.CHANNEL_FLOATING)
            .setContentTitle("悬浮表情面板运行中")
            .setContentText("点击悬浮球展开；通知可隐藏/停止")
            .setSmallIcon(R.drawable.ic_launcher)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(1, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        } else {
            startForeground(1, notif)
        }
    }

    private fun baseParams(sizePx: Int): WindowManager.LayoutParams {
        val flags = WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
            WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or
            WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS
        return WindowManager.LayoutParams(
            sizePx, sizePx,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            flags,
            PixelFormat.TRANSLUCENT
        )
    }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    private fun circle(color: Int): GradientDrawable = GradientDrawable().apply {
        shape = GradientDrawable.OVAL
        setColor(color)
        setStroke(dp(2), Color.parseColor("#2EC4B6"))
    }

    private fun showBall() {
        val size = dp(prefs.floatingSizeDp.coerceIn(40, 96))
        val iv = ImageView(this).apply {
            setImageResource(R.drawable.ic_launcher)
            background = circle(Color.parseColor("#CC16181C"))
            alpha = prefs.floatingAlpha.coerceIn(0.3f, 1f)
            setOnClickListener { expand() }
        }
        val lp = baseParams(size)
        lp.gravity = Gravity.END or Gravity.CENTER_VERTICAL
        lp.x = dp(8)
        wm.addView(iv, lp)
        ballView = iv
        ballLp = lp
    }

    private fun expand() {
        if (panelView != null) return
        val panel = buildPanel()
        val lp = baseParams(WindowManager.LayoutParams.WRAP_CONTENT)
        lp.width = dp(300)
        lp.height = WindowManager.LayoutParams.WRAP_CONTENT
        lp.gravity = Gravity.CENTER
        wm.addView(panel, lp)
        panelView = panel
        panelLp = lp
        ballView?.let { runCatching { wm.removeView(it) } }
        ballView = null
    }

    private fun collapse() {
        panelView?.let { runCatching { wm.removeView(it) } }
        panelView = null
        panelLp = null
        itemsRow = null
        if (ballView == null) showBall()
    }

    private fun setFocusable(focus: Boolean) {
        focused = focus
        val lp = panelLp ?: return
        lp.flags = if (focus) {
            WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS
        } else {
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or
                WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS
        }
        panelView?.let { runCatching { wm.updateViewLayout(it, lp) } }
    }

    private fun buildPanel(): View {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), dp(12), dp(14), dp(14))
            background = GradientDrawable().apply {
                cornerRadius = dp(18).toFloat()
                setColor(Color.parseColor("#F216181C"))
                setStroke(dp(1), Color.parseColor("#333842"))
            }
        }
        // 标题行
        val header = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        header.addView(TextView(this).apply {
            text = "表情面板"
            setTextColor(Color.parseColor("#E6E7EA"))
            textSize = 16f
        }, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        header.addView(TextView(this).apply {
            text = "收起"
            setTextColor(Color.parseColor("#9AA0A6"))
            setPadding(dp(8), 0, 0, 0)
            setOnClickListener { collapse() }
        })
        root.addView(header)

        // 搜索框（点击时临时获焦，允许拉起输入法）
        val search = EditText(this).apply {
            hint = "搜索标签 / emoji"
            setTextColor(Color.parseColor("#E6E7EA"))
            setHintTextColor(Color.parseColor("#6E7378"))
            setBackgroundColor(Color.parseColor("#1D2025"))
            setSingleLine()
            setOnTouchListener { _, _ -> setFocusable(true); false }
        }
        root.addView(search, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT
        ))

        // 表情缩略图行（横向滚动）
        val hsv = android.widget.HorizontalScrollView(this)
        val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; setPadding(0, dp(8), 0, 0) }
        hsv.addView(row)
        itemsRow = row
        root.addView(hsv, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT
        ))

        fun render(filter: String) {
            row.removeAllViews()
            val f = filter.trim().lowercase()
            var count = 0
            outer@ for (pack in manifest.packs) {
                for (item in pack.items) {
                    if (f.isNotEmpty() && item.tags.none { it.lowercase().contains(f) }) continue
                    row.addView(buildThumb(pack, item))
                    count++
                    if (count >= 60) break@outer
                }
            }
            if (count == 0) {
                row.addView(TextView(this).apply {
                    text = "没有表情 — 先在「同步」页扫码同步"
                    setTextColor(Color.parseColor("#9AA0A6"))
                    setPadding(dp(4), dp(8), dp(4), dp(8))
                })
            }
        }
        render("")
        search.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) { render(s?.toString().orEmpty()) }
            override fun afterTextChanged(s: Editable?) {}
        })
        return root
    }

    private fun buildThumb(pack: VaultPack, item: VaultItem): View {
        val size = dp(64)
        val iv = ImageView(this)
        val thumb = repo.thumbFile(pack, item)
        if (thumb.isFile) {
            runCatching { BitmapFactory.decodeFile(thumb.absolutePath)?.let { iv.setImageBitmap(it) } }
        }
        iv.layoutParams = LinearLayout.LayoutParams(size, size).apply { setMargins(dp(4), 0, dp(4), 0) }
        iv.setOnClickListener { sendSticker(pack, item) }
        return iv
    }

    private fun sendSticker(pack: VaultPack, item: VaultItem) {
        val media = repo.mediaFile(pack, item)
        if (!media.isFile) {
            Toast.makeText(this, "文件缺失，请重新同步", Toast.LENGTH_SHORT).show()
            return
        }
        val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", media)
        val mime = if (item.media_ext.equals("gif", true)) "image/gif" else "image/png"
        // 瞬时获焦 → 写剪贴板 → 恢复 → 收起
        setFocusable(true)
        android.os.Handler(mainLooper).postDelayed({
            runCatching { ClipboardSender.send(this, uri, mime) }
                .onFailure { Toast.makeText(this, "写入剪贴板失败", Toast.LENGTH_SHORT).show() }
            setFocusable(false)
            if (prefs.autoCollapse) collapse()
            Toast.makeText(this, "已复制，点击输入框粘贴发送", Toast.LENGTH_SHORT).show()
        }, 80)
    }
}

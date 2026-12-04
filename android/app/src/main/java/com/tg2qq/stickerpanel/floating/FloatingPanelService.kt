package com.tg2qq.stickerpanel.floating

import android.app.AlertDialog
import android.app.Notification
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.content.res.Configuration
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.text.Editable
import android.text.TextWatcher
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.recyclerview.widget.GridLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.tg2qq.stickerpanel.App
import com.tg2qq.stickerpanel.R
import com.tg2qq.stickerpanel.data.VaultItem
import com.tg2qq.stickerpanel.data.VaultManifest
import com.tg2qq.stickerpanel.data.VaultPack
import com.tg2qq.stickerpanel.data.VaultRepository
import com.tg2qq.stickerpanel.util.Prefs

private fun dpx(ctx: Context, v: Int): Int = (v * ctx.resources.displayMetrics.density).toInt()

/** 主题调色（浅色默认 / 深色可选）。 */
private data class Palette(
    val panel: Int, val tile: Int, val tileBorder: Int,
    val text: Int, val textDim: Int, val chip: Int, val accent: Int, val ball: Int,
)

/**
 * 悬浮表情面板服务：贴边半透明悬浮球 → 点击展开居中磨砂面板 → 单击表情写入剪贴板。
 *
 * 真机反馈修复：改为 **MediaStore 兼容写入**（默认）为主通道，配合全输入法/QQ/微信授权，
 * 解决"输入法显示【图片】但 QQ 粘贴无反应"。长按可分享到 QQ/微信或放大预览。
 */
class FloatingPanelService : Service() {

    private lateinit var wm: WindowManager
    private lateinit var repo: VaultRepository
    private lateinit var prefs: Prefs
    private var manifest: VaultManifest = VaultManifest()

    private var ballView: View? = null
    private var panelView: View? = null
    private var panelLp: WindowManager.LayoutParams? = null
    private var adapter: StickerAdapter? = null
    private var pillViews: MutableList<Pair<String?, TextView>> = mutableListOf()

    private var currentGroupKey: String? = null
    private var currentQuery: String = ""
    private var panelWidthPx: Int = 0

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
    // 前台通知
    // ------------------------------------------------------------------ //
    private fun startAsForeground() {
        val notif: Notification = Notification.Builder(this, App.CHANNEL_FLOATING)
            .setContentTitle("悬浮表情面板运行中")
            .setContentText("点击悬浮球展开；长按表情可分享/预览")
            .setSmallIcon(R.drawable.ic_launcher)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(1, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        } else {
            startForeground(1, notif)
        }
    }

    // ------------------------------------------------------------------ //
    // 参数与调色
    // ------------------------------------------------------------------ //
    private fun overlayParams(): WindowManager.LayoutParams {
        val flags = WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
            WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or
            WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS
        return WindowManager.LayoutParams(
            WindowManager.LayoutParams.WRAP_CONTENT, WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY, flags, PixelFormat.TRANSLUCENT
        )
    }

    private fun palette(): Palette {
        val night = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
            Configuration.UI_MODE_NIGHT_YES
        return if (night) {
            Palette(0xFF1C1F26.toInt(), 0xFF2B303B.toInt(), 0xFF3A404C.toInt(),
                0xFFE6E7EA.toInt(), 0xFF9AA0A6.toInt(), 0xFF2B303B.toInt(), 0xFF2EC4B6.toInt(),
                0xCC1C1F26.toInt())
        } else {
            Palette(0xFFF4F5F7.toInt(), 0xFFFFFFFF.toInt(), 0xFFE4E6EB.toInt(),
                0xFF1B1D22.toInt(), 0xFF7A7F88.toInt(), 0xFFFFFFFF.toInt(), 0xFF2EC4B6.toInt(),
                0xCCF4F5F7.toInt())
        }
    }

    private fun rounded(color: Int, radiusDp: Int, borderColor: Int? = null): GradientDrawable =
        GradientDrawable().apply {
            cornerRadius = dpx(this@FloatingPanelService, radiusDp).toFloat()
            setColor(color)
            if (borderColor != null) setStroke(dpx(this@FloatingPanelService, 1), borderColor)
        }

    // ------------------------------------------------------------------ //
    // 悬浮球
    // ------------------------------------------------------------------ //
    private fun showBall() {
        val size = dpx(this, prefs.floatingSizeDp.coerceIn(44, 96))
        val iv = ImageView(this).apply {
            setImageResource(R.drawable.ic_launcher)
            val pal = palette()
            background = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                setColor(pal.ball)
                setStroke(dpx(this@FloatingPanelService, 1), 0x33000000)
            }
            alpha = prefs.floatingAlpha.coerceIn(0.4f, 1f)
            setOnClickListener { expand() }
        }
        val lp = overlayParams().apply {
            width = size; height = size
            gravity = Gravity.END or Gravity.CENTER_VERTICAL
            x = dpx(this@FloatingPanelService, 10)
        }
        wm.addView(iv, lp)
        ballView = iv
    }

    // ------------------------------------------------------------------ //
    // 展开 / 收起
    // ------------------------------------------------------------------ //
    private fun expand() {
        if (panelView != null) return
        val dm = resources.displayMetrics
        panelWidthPx = (dm.widthPixels * 0.94f).toInt()
        val panelHeightPx = (dm.heightPixels * 0.40f).toInt()
        val pal = palette()
        val panel = buildPanel(pal)
        val lp = overlayParams().apply {
            width = panelWidthPx
            height = panelHeightPx
            gravity = Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL
            y = dpx(this@FloatingPanelService, 8)
        }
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
        adapter = null
        pillViews = mutableListOf()
        if (ballView == null) showBall()
    }

    private fun setFocusable(focus: Boolean) {
        val lp = panelLp ?: return
        lp.flags = if (focus) {
            WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or
                WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS
        } else {
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or
                WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS
        }
        panelView?.let { runCatching { wm.updateViewLayout(it, lp) } }
    }

    // ------------------------------------------------------------------ //
    // 面板构建
    // ------------------------------------------------------------------ //
    private fun buildPanel(pal: Palette): View {
        val pad = dpx(this, 10)
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, dpx(this@FloatingPanelService, 8), pad, dpx(this@FloatingPanelService, 8))
            background = rounded(pal.panel, 20, pal.tileBorder)
        }

        // 第 1 行：紧凑工具行（搜索框 + 收起）
        val row1 = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        val search = EditText(this).apply {
            hint = "搜索标签 / 表情"
            textSize = 14f
            setTextColor(pal.text)
            setHintTextColor(pal.textDim)
            background = rounded(pal.chip, 20, pal.tileBorder)
            setPadding(dpx(this@FloatingPanelService, 14), 0, dpx(this@FloatingPanelService, 14), 0)
            setSingleLine(true)
            setOnTouchListener { _, _ -> setFocusable(true); false }
        }
        val searchLp = LinearLayout.LayoutParams(0, dpx(this, 38), 1f)
        searchLp.marginEnd = dpx(this, 8)
        row1.addView(search, searchLp)
        // 极简发送模式胶囊：点一下循环 QQ分享 → 剪贴板 → 存相册
        val modePill = TextView(this).apply {
            text = SendMode.from(prefs.sendMode).label
            textSize = 12f
            gravity = Gravity.CENTER
            setTextColor(pal.textDim)
            background = rounded(pal.chip, 16, pal.tileBorder)
            setPadding(dpx(this@FloatingPanelService, 10), 0, dpx(this@FloatingPanelService, 10), 0)
            setOnClickListener {
                val next = when (SendMode.from(prefs.sendMode)) {
                    SendMode.QQ_SHARE -> SendMode.CLIPBOARD
                    SendMode.CLIPBOARD -> SendMode.ALBUM
                    SendMode.ALBUM -> SendMode.QQ_SHARE
                }
                prefs.sendMode = next.key
                text = next.label
                Toast.makeText(this@FloatingPanelService, "发送模式：${next.label}", Toast.LENGTH_SHORT).show()
            }
        }
        val modeLp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT, dpx(this, 34))
        modeLp.marginEnd = dpx(this, 8)
        row1.addView(modePill, modeLp)
        val close = TextView(this).apply {
            text = "✕"
            gravity = Gravity.CENTER
            textSize = 18f
            setTextColor(pal.textDim)
            background = rounded(pal.chip, 20, pal.tileBorder)
            setOnClickListener { collapse() }
        }
        row1.addView(close, LinearLayout.LayoutParams(dpx(this, 38), dpx(this, 38)))
        root.addView(row1, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, dpx(this, 40)))

        // 第 2 行：横向可滑动分组胶囊
        val pillScroll = android.widget.HorizontalScrollView(this).apply {
            isHorizontalScrollBarEnabled = false
            setPadding(0, dpx(this@FloatingPanelService, 6), 0, 0)
        }
        val pillRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        pillScroll.addView(pillRow)
        root.addView(pillScroll, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, dpx(this, 38)))

        rebuildPills(pillRow, pal)
        stylePills(pal)

        // 表情网格
        val recycler = RecyclerView(this).apply {
            layoutManager = GridLayoutManager(this@FloatingPanelService, 4)
            overScrollMode = View.OVER_SCROLL_ALWAYS
            clipToPadding = false
            setPadding(0, dpx(this@FloatingPanelService, 6), 0, 0)
        }
        val cell = (panelWidthPx - pad * 2) / 4
        val ad = StickerAdapter(cell, pal, repo,
            onClick = { pack, item -> sendSticker(pack, item) },
            onLong = { pack, item -> showItemMenu(pack, item) })
        recycler.adapter = ad
        adapter = ad
        root.addView(recycler, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))

        // 搜索监听
        search.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {
                currentQuery = s?.toString().orEmpty()
                refreshItems()
            }
            override fun afterTextChanged(s: Editable?) {}
        })

        refreshItems()
        return root
    }

    private fun rebuildPills(pillRow: LinearLayout, pal: Palette) {
        pillRow.removeAllViews()
        pillViews = mutableListOf()
        val entries = ArrayList<Pair<String?, String>>()
        entries.add(null to "全部")
        entries.add("recent" to "最近")
        for (g in manifest.groups) entries.add(g.id to g.name)
        for ((key, label) in entries) {
            val tv = TextView(this).apply {
                text = label
                textSize = 13f
                maxLines = 1
                ellipsize = android.text.TextUtils.TruncateAt.END
                gravity = Gravity.CENTER
                setPadding(dpx(this@FloatingPanelService, 14), 0, dpx(this@FloatingPanelService, 14), 0)
                setOnClickListener {
                    currentGroupKey = key
                    stylePills(pal)
                    refreshItems()
                }
            }
            val lp = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, dpx(this, 32))
            lp.marginEnd = dpx(this, 8)
            pillRow.addView(tv, lp)
            pillViews.add(key to tv)
        }
    }

    private fun stylePills(pal: Palette) {
        for ((key, tv) in pillViews) {
            val selected = key == currentGroupKey
            tv.background = rounded(if (selected) pal.accent else pal.chip, 16, pal.tileBorder)
            tv.setTextColor(if (selected) 0xFF06110F.toInt() else pal.textDim)
        }
    }

    // ------------------------------------------------------------------ //
    // 数据过滤
    // ------------------------------------------------------------------ //
    private fun allPairs(): List<Pair<VaultPack, VaultItem>> =
        manifest.packs.flatMap { p -> p.items.map { p to it } }

    private fun filteredItems(): List<Pair<VaultPack, VaultItem>> {
        val base = when (currentGroupKey) {
            null -> allPairs()
            "recent" -> allPairs().sortedByDescending { it.second.created_at }.take(120)
            else -> allPairs().filter { it.first.group_id == currentGroupKey }
        }
        val q = currentQuery.trim().lowercase()
        val filtered = if (q.isEmpty()) base else base.filter { (pack, item) ->
            item.tags.any { it.lowercase().contains(q) } || pack.title.lowercase().contains(q)
        }
        return filtered.take(400)
    }

    private fun refreshItems() {
        adapter?.submit(filteredItems())
    }

    // ------------------------------------------------------------------ //
    // 发送
    // ------------------------------------------------------------------ //
    private fun sendSticker(pack: VaultPack, item: VaultItem) {
        val payload = StickerSender.resolve(this, repo.mediaFile(pack, item), item.media_ext)
        if (payload == null) {
            Toast.makeText(this, "文件缺失，请重新同步", Toast.LENGTH_SHORT).show()
            return
        }
        val mode = SendMode.from(prefs.sendMode)
        try {
            when (mode) {
                SendMode.QQ_SHARE -> {
                    StickerSender.qqShare(this, payload)
                    if (prefs.autoCollapse) collapse()
                    Toast.makeText(this, "已打开 QQ 分享", Toast.LENGTH_SHORT).show()
                }
                SendMode.CLIPBOARD -> {
                    setFocusable(true)
                    Handler(mainLooper).postDelayed({
                        try {
                            StickerSender.clipboardCopy(this, payload)
                            Toast.makeText(this, "已复制，粘贴发送", Toast.LENGTH_SHORT).show()
                        } catch (e: Throwable) {
                            Toast.makeText(
                                this, "复制失败：${e.javaClass.simpleName}", Toast.LENGTH_SHORT
                            ).show()
                        } finally {
                            setFocusable(false)
                            if (prefs.autoCollapse) collapse()
                        }
                    }, 80)
                }
                SendMode.ALBUM -> {
                    StickerSender.saveToAlbum(this, payload)
                    if (prefs.autoCollapse) collapse()
                    Toast.makeText(this, "已存相册，可从 QQ 相册气泡选", Toast.LENGTH_SHORT).show()
                }
            }
        } catch (e: Throwable) {
            Toast.makeText(
                this, "发送失败：${e.javaClass.simpleName}: ${e.message}", Toast.LENGTH_SHORT
            ).show()
        }
    }

    // ------------------------------------------------------------------ //
    // 长按菜单 / 预览
    // ------------------------------------------------------------------ //
    private fun showItemMenu(pack: VaultPack, item: VaultItem) {
        val payload = StickerSender.resolve(this, repo.mediaFile(pack, item), item.media_ext) ?: return
        val options = arrayOf("分享到 QQ", "分享到微信", "放大预览")
        val dlg = AlertDialog.Builder(this, android.R.style.Theme_DeviceDefault_Dialog_Alert)
            .setItems(options) { _, which ->
                when (which) {
                    0 -> runCatching { StickerSender.shareToPackage(this, payload, "com.tencent.mobileqq") }
                        .onFailure { Toast.makeText(this, "分享失败：${it.javaClass.simpleName}", Toast.LENGTH_SHORT).show() }
                    1 -> runCatching { StickerSender.shareToPackage(this, payload, "com.tencent.mm") }
                        .onFailure { Toast.makeText(this, "分享失败：${it.javaClass.simpleName}", Toast.LENGTH_SHORT).show() }
                    else -> showPreview(payload)
                }
            }
            .create()
        dlg.window?.setType(WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY)
        runCatching { dlg.show() }
    }

    private fun showPreview(payload: StickerSender.Payload) {
        val bmp = BitmapFactory.decodeFile(payload.file.absolutePath) ?: return
        val overlay = FrameLayout(this).apply {
            setBackgroundColor(0xCC000000.toInt())
            setOnClickListener { runCatching { wm.removeView(this) } }
        }
        val iv = ImageView(this).apply {
            setImageBitmap(bmp)
            scaleType = ImageView.ScaleType.FIT_CENTER
        }
        overlay.addView(iv, FrameLayout.LayoutParams(
            FrameLayout.LayoutParams.MATCH_PARENT,
            FrameLayout.LayoutParams.WRAP_CONTENT,
            Gravity.CENTER
        ).apply { setMargins(dpx(this@FloatingPanelService, 24), 0, dpx(this@FloatingPanelService, 24), 0) })
        val lp = overlayParams().apply {
            width = WindowManager.LayoutParams.MATCH_PARENT
            height = WindowManager.LayoutParams.MATCH_PARENT
        }
        wm.addView(overlay, lp)
    }

    // ------------------------------------------------------------------ //
    // RecyclerView 适配器
    // ------------------------------------------------------------------ //
    private class StickerAdapter(
        private val cell: Int,
        private val pal: Palette,
        private val repo: VaultRepository,
        private val onClick: (VaultPack, VaultItem) -> Unit,
        private val onLong: (VaultPack, VaultItem) -> Unit,
    ) : RecyclerView.Adapter<StickerAdapter.VH>() {

        private var items: List<Pair<VaultPack, VaultItem>> = emptyList()
        private val cache = HashMap<String, Bitmap?>()

        fun submit(list: List<Pair<VaultPack, VaultItem>>) {
            items = list
            notifyDataSetChanged()
        }

        class VH(val container: FrameLayout, val iv: ImageView) : RecyclerView.ViewHolder(container)

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
            val ctx = parent.context
            val container = FrameLayout(ctx).apply {
                layoutParams = RecyclerView.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, cell)
                setPadding(dpx(ctx, 3), dpx(ctx, 3), dpx(ctx, 3), dpx(ctx, 3))
            }
            val bg = GradientDrawable().apply {
                cornerRadius = dpx(ctx, 12).toFloat()
                setColor(pal.tile)
                setStroke(dpx(ctx, 1), pal.tileBorder)
            }
            container.background = bg
            val iv = ImageView(ctx).apply {
                layoutParams = FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT)
                scaleType = ImageView.ScaleType.FIT_CENTER
                setPadding(dpx(ctx, 6), dpx(ctx, 6), dpx(ctx, 6), dpx(ctx, 6))
            }
            container.addView(iv)
            return VH(container, iv)
        }

        override fun onBindViewHolder(holder: VH, position: Int) {
            val (pack, item) = items[position]
            val bmp = if (cache.containsKey(item.md5)) cache[item.md5]
            else runCatching { BitmapFactory.decodeFile(repo.thumbFile(pack, item).absolutePath) }
                .getOrNull().also { cache[item.md5] = it }
            holder.iv.setImageBitmap(bmp)
            holder.container.setOnClickListener { onClick(pack, item) }
            holder.container.setOnLongClickListener { onLong(pack, item); true }
        }

        override fun getItemCount(): Int = items.size
    }
}

package com.tg2qq.stickerpanel

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanIntentResult
import com.journeyapps.barcodescanner.ScanOptions

/** 扫码 Activity：用 ZXing 内嵌扫描器读取 PC 端二维码，回传原始文本。 */
class QrScanActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val launcher = registerForActivityResult(ScanContract()) { result: ScanIntentResult ->
            if (result.contents != null) {
                setResult(RESULT_OK, Intent().putExtra(EXTRA_SCAN_RESULT, result.contents))
            } else {
                setResult(RESULT_CANCELED)
            }
            finish()
        }
        val options = ScanOptions()
            .setDesiredBarcodeFormats(ScanOptions.QR_CODE)
            .setPrompt("扫描 PC 端「同步到手机」二维码")
            .setBeepEnabled(false)
            .setOrientationLocked(false)
        launcher.launch(options)
    }

    companion object {
        const val EXTRA_SCAN_RESULT = "SCAN_RESULT"
    }
}

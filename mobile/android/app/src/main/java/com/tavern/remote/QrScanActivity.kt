package com.tavern.remote

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Bundle
import android.provider.Settings
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.camera.core.CameraSelector
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageProxy
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.core.content.ContextCompat
import com.google.zxing.BarcodeFormat
import com.google.zxing.BinaryBitmap
import com.google.zxing.DecodeHintType
import com.google.zxing.MultiFormatReader
import com.google.zxing.NotFoundException
import com.google.zxing.PlanarYUVLuminanceSource
import com.google.zxing.common.HybridBinarizer
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

class QrScanActivity : AppCompatActivity() {

    private lateinit var previewView: PreviewView
    private lateinit var permissionBox: LinearLayout
    private lateinit var permissionMessage: TextView
    private lateinit var grantButton: Button

    private val analysisExecutor: ExecutorService = Executors.newSingleThreadExecutor { r ->
        Thread(r, "tavern-qr-analyzer").apply { isDaemon = true }
    }
    private val delivered = AtomicBoolean(false)
    private var cameraProvider: ProcessCameraProvider? = null

    private val cameraPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        if (granted) {
            permissionBox.visibility = View.GONE
            startCamera()
        } else {
            showPermissionDenied(permanentlyDenied = !shouldShowRequestPermissionRationale(Manifest.permission.CAMERA))
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_qr_scan)

        previewView = findViewById(R.id.cameraPreview)
        permissionBox = findViewById(R.id.scannerPermissionBox)
        permissionMessage = findViewById(R.id.scannerPermissionMessage)
        grantButton = findViewById(R.id.btnScannerGrantPermission)

        findViewById<Button>(R.id.btnScannerBack).setOnClickListener {
            setResult(Activity.RESULT_CANCELED)
            finish()
        }

        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            startCamera()
        } else {
            cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
        }
    }

    override fun onDestroy() {
        cameraProvider?.unbindAll()
        analysisExecutor.shutdownNow()
        super.onDestroy()
    }

    private fun showPermissionDenied(permanentlyDenied: Boolean) {
        permissionBox.visibility = View.VISIBLE
        permissionMessage.setText(R.string.scanner_permission_denied)
        grantButton.text = if (permanentlyDenied) "前往系统权限设置" else getString(R.string.btn_grant_camera)
        grantButton.setOnClickListener {
            if (permanentlyDenied) {
                val intent = Intent(
                    Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.parse("package:$packageName"),
                )
                startActivity(intent)
            } else {
                cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
            }
        }
    }

    private fun startCamera() {
        val providerFuture = ProcessCameraProvider.getInstance(this)
        providerFuture.addListener(
            {
                val provider = try {
                    providerFuture.get()
                } catch (_: Exception) {
                    return@addListener
                }
                cameraProvider = provider

                val preview = Preview.Builder().build().also {
                    it.setSurfaceProvider(previewView.surfaceProvider)
                }

                val analyzer = ImageAnalysis.Builder()
                    .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
                    .build()
                analyzer.setAnalyzer(analysisExecutor, QrFrameAnalyzer())

                try {
                    provider.unbindAll()
                    provider.bindToLifecycle(
                        this,
                        CameraSelector.DEFAULT_BACK_CAMERA,
                        preview,
                        analyzer,
                    )
                } catch (_: Exception) {
                    permissionBox.visibility = View.VISIBLE
                    permissionMessage.text = "未能打开后置相机，请返回后使用手动连接"
                    grantButton.visibility = View.GONE
                }
            },
            ContextCompat.getMainExecutor(this),
        )
    }

    private inner class QrFrameAnalyzer : ImageAnalysis.Analyzer {
        private val reader = MultiFormatReader().apply {
            setHints(
                mapOf(
                    DecodeHintType.POSSIBLE_FORMATS to listOf(BarcodeFormat.QR_CODE),
                    DecodeHintType.TRY_HARDER to true,
                ),
            )
        }

        override fun analyze(image: ImageProxy) {
            try {
                if (delivered.get()) return
                val plane = image.planes.firstOrNull() ?: return
                val width = image.width
                val height = image.height
                if (width <= 0 || height <= 0) return

                val yBytes = extractLuminance(plane, width, height)
                val source = PlanarYUVLuminanceSource(
                    yBytes,
                    width,
                    height,
                    0,
                    0,
                    width,
                    height,
                    false,
                )
                val bitmap = BinaryBitmap(HybridBinarizer(source))
                val result = try {
                    reader.decodeWithState(bitmap)
                } catch (_: NotFoundException) {
                    null
                } finally {
                    reader.reset()
                }
                if (result != null && result.text.isNotBlank() && delivered.compareAndSet(false, true)) {
                    runOnUiThread {
                        setResult(
                            Activity.RESULT_OK,
                            Intent().putExtra(EXTRA_QR_RAW, result.text),
                        )
                        finish()
                    }
                }
            } finally {
                image.close()
            }
        }

        private fun extractLuminance(
            plane: ImageProxy.PlaneProxy,
            width: Int,
            height: Int,
        ): ByteArray {
            val buffer = plane.buffer
            val rowStride = plane.rowStride
            val pixelStride = plane.pixelStride
            val out = ByteArray(width * height)
            buffer.rewind()
            if (rowStride == width && pixelStride == 1) {
                val count = minOf(out.size, buffer.remaining())
                buffer.get(out, 0, count)
                return out
            }
            val rowData = ByteArray(rowStride)
            for (row in 0 until height) {
                val remaining = buffer.remaining()
                if (remaining <= 0) break
                val toRead = minOf(rowStride, remaining)
                buffer.get(rowData, 0, toRead)
                if (pixelStride == 1) {
                    val copyLen = minOf(width, toRead)
                    System.arraycopy(rowData, 0, out, row * width, copyLen)
                } else {
                    for (col in 0 until width) {
                        val idx = col * pixelStride
                        out[row * width + col] = if (idx < toRead) rowData[idx] else 0
                    }
                }
            }
            return out
        }
    }

    companion object {
        const val EXTRA_QR_RAW = "extra_qr_raw"
    }
}

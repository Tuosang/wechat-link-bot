package com.yanxu.wxbot.bridge

import android.Manifest
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.lifecycle.lifecycleScope
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import com.yanxu.wxbot.bridge.store.Settings as AppSettings
import com.yanxu.wxbot.bridge.svc.BridgeService
import com.yanxu.wxbot.bridge.svc.NotifyService
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch

class MainActivity : ComponentActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Auto-start BridgeService when the app is opened and the user has
        // previously enabled wxbot. Avoids the manual toggle dance after
        // every APK reinstall (DataStore prefs survive reinstall, but the
        // service does not, so without this users have to re-toggle the
        // Switch each time).
        val app = applicationContext as BridgeApp
        lifecycleScope.launch {
            val settings = app.prefs.flow.first()
            if (settings.enabled) {
                BridgeService.start(this@MainActivity)
            }
        }
        setContent {
            MaterialTheme {
                Surface(modifier = Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
                    SettingsScreen()
                }
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun SettingsScreen() {
    val ctx = LocalContext.current
    val app = (ctx.applicationContext as BridgeApp)
    val prefs = app.prefs
    val scope = rememberCoroutineScope()

    val settings by prefs.flow.collectAsState(initial = AppSettings())

    var host by remember { mutableStateOf(settings.host) }
    var portText by remember { mutableStateOf(settings.port.toString()) }
    var token by remember { mutableStateOf(settings.token) }
    var packagesText by remember { mutableStateOf(settings.packages.joinToString(",")) }

    // Re-sync local form state when DataStore emits a new snapshot (e.g. first
    // composition after read finishes).
    androidx.compose.runtime.LaunchedEffect(settings) {
        host = settings.host
        portText = settings.port.toString()
        token = settings.token
        packagesText = settings.packages.joinToString(",")
    }

    val listenerEnabled = remember(settings) { isNotificationListenerEnabled(ctx) }

    val postNotifLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { /* result ignored — UI just rerenders */ }

    Scaffold(
        topBar = { TopAppBar(title = { Text(text = ctx.getString(R.string.title_settings)) }) }
    ) { padding: PaddingValues ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .verticalScroll(rememberScrollState())
                .padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            // ---- Connection card ----
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text(text = ctx.getString(R.string.status_label), style = MaterialTheme.typography.labelLarge)
                    val label = if (settings.enabled) "running" else "stopped"
                    Text(text = label, style = MaterialTheme.typography.bodyLarge)

                    Spacer(Modifier.height(4.dp))
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Switch(
                            checked = settings.enabled,
                            onCheckedChange = { enabled ->
                                scope.launch {
                                    prefs.update { it.copy(enabled = enabled) }
                                    if (enabled) BridgeService.start(ctx) else BridgeService.stop(ctx)
                                }
                            },
                        )
                        Text(
                            text = if (settings.enabled)
                                ctx.getString(R.string.action_stop)
                            else
                                ctx.getString(R.string.action_start),
                            modifier = Modifier.padding(start = 12.dp),
                        )
                    }
                }
            }

            // ---- Form ----
            OutlinedTextField(
                value = host,
                onValueChange = { host = it.trim() },
                label = { Text(ctx.getString(R.string.label_host)) },
                placeholder = { Text(ctx.getString(R.string.hint_host)) },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
            )
            OutlinedTextField(
                value = portText,
                onValueChange = { portText = it.filter(Char::isDigit).take(5) },
                label = { Text(ctx.getString(R.string.label_port)) },
                placeholder = { Text(ctx.getString(R.string.hint_port)) },
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
            )
            OutlinedTextField(
                value = token,
                onValueChange = { token = it },
                label = { Text(ctx.getString(R.string.label_token)) },
                placeholder = { Text(ctx.getString(R.string.hint_token)) },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
            )
            OutlinedTextField(
                value = packagesText,
                onValueChange = { packagesText = it },
                label = { Text(ctx.getString(R.string.label_packages)) },
                placeholder = { Text(ctx.getString(R.string.hint_packages)) },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
            )

            Button(
                onClick = {
                    scope.launch {
                        val port = portText.toIntOrNull() ?: 9876
                        val pkgs = packagesText
                            .split(",")
                            .map { it.trim() }
                            .filter { it.isNotEmpty() }
                            .ifEmpty { listOf("com.tencent.mm") }
                        prefs.update {
                            it.copy(
                                host = host.trim(),
                                port = port,
                                token = token,
                                packages = pkgs,
                            )
                        }
                    }
                },
                modifier = Modifier.fillMaxWidth(),
            ) {
                Text(ctx.getString(R.string.action_save))
            }

            // ---- Permissions / settings shortcuts ----
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    val hint = if (listenerEnabled)
                        ctx.getString(R.string.hint_listener_enabled)
                    else
                        ctx.getString(R.string.hint_listener_disabled)
                    Text(hint, style = MaterialTheme.typography.bodyMedium)

                    OutlinedButton(
                        onClick = { ctx.startActivity(buildNotificationListenerSettingsIntent(ctx)) },
                        modifier = Modifier.fillMaxWidth(),
                    ) { Text(ctx.getString(R.string.action_open_notification_access)) }

                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                        val granted = ContextCompat.checkSelfPermission(
                            ctx, Manifest.permission.POST_NOTIFICATIONS
                        ) == PackageManager.PERMISSION_GRANTED
                        if (!granted) {
                            OutlinedButton(
                                onClick = { postNotifLauncher.launch(Manifest.permission.POST_NOTIFICATIONS) },
                                modifier = Modifier.fillMaxWidth(),
                            ) { Text(ctx.getString(R.string.action_request_post_notifications)) }
                        }
                    }
                }
            }

            Spacer(Modifier.height(16.dp))
            Box(modifier = Modifier.fillMaxWidth(), contentAlignment = Alignment.Center) {
                Text(text = "v${BuildConfig.APK_VERSION}", style = MaterialTheme.typography.labelSmall)
            }
        }
    }
}

/** Intent that opens "Notification access" settings screen. */
private fun buildNotificationListenerSettingsIntent(ctx: android.content.Context): Intent {
    // Prefer the per-listener detail intent on API 31+ so the user lands directly
    // on the toggle for our service; fall back to the global list otherwise.
    return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        val component = ComponentName(ctx, NotifyService::class.java)
        Intent(Settings.ACTION_NOTIFICATION_LISTENER_DETAIL_SETTINGS).apply {
            putExtra(Settings.EXTRA_NOTIFICATION_LISTENER_COMPONENT_NAME, component.flattenToString())
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
    } else {
        Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
    }
}

/** Returns true when our [NotifyService] is in the system's enabled-listener set. */
private fun isNotificationListenerEnabled(ctx: android.content.Context): Boolean {
    val pkg = ctx.packageName
    val flat = Settings.Secure.getString(ctx.contentResolver, "enabled_notification_listeners") ?: return false
    if (flat.isEmpty()) return false
    val target = ComponentName(ctx, NotifyService::class.java)
    return flat.split(":").any {
        val cn = ComponentName.unflattenFromString(it)
        cn != null && cn.packageName == pkg && cn.className == target.className
    }
}

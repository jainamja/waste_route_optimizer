package com.wasteroute.driver;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.PowerManager;
import android.net.Uri;
import android.provider.Settings;
import android.util.Log;

import androidx.core.app.NotificationCompat;
import androidx.core.content.ContextCompat;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

@CapacitorPlugin(name = "BackgroundLocation")
public class BackgroundLocationPlugin extends Plugin {

    private static final String TAG = "BackgroundLocation";
    private static final String ALERT_CHANNEL_ID = "DispatchAlertChannel";

    private boolean hasAnyLocationPermission(Context ctx) {
        return ContextCompat.checkSelfPermission(ctx, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
                || ContextCompat.checkSelfPermission(ctx, Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    @PluginMethod
    public void start(PluginCall call) {
        try {
            Context ctx = getContext();
            if (ctx == null || !hasAnyLocationPermission(ctx)) {
                call.reject("Location permission not granted");
                return;
            }

            String driverId = call.getString("driverId");
            String truckId = call.getString("truckId");
            String idToken = call.getString("idToken");
            String flaskToken = call.getString("flaskToken");

            if (!ForegroundServiceGuard.isNonEmpty(driverId) && ForegroundServiceGuard.isNonEmpty(truckId)) {
                driverId = truckId;
            }
            if (!ForegroundServiceGuard.isNonEmpty(truckId) && ForegroundServiceGuard.isNonEmpty(driverId)) {
                truckId = driverId;
            }

            if (!ForegroundServiceGuard.isNonEmpty(driverId)) {
                call.reject("Must provide driverId or truckId");
                return;
            }

            LocationService.updateTokens(idToken, flaskToken);

            Intent intent = new Intent(ctx, LocationService.class);
            intent.putExtra("driverId", driverId);
            intent.putExtra("truckId", truckId);
            if (ForegroundServiceGuard.isNonEmpty(idToken)) {
                intent.putExtra("idToken", idToken);
            }
            if (ForegroundServiceGuard.isNonEmpty(flaskToken)) {
                intent.putExtra("flaskToken", flaskToken);
            }

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                ctx.startForegroundService(intent);
            } else {
                ctx.startService(intent);
            }

            call.resolve();
        } catch (Exception e) {
            Log.e(TAG, "Failed to start LocationService safely: " + e.getMessage(), e);
            call.reject("Unable to start background location service: " + e.getMessage());
        }
    }

    @PluginMethod
    public void updateToken(PluginCall call) {
        try {
            String idToken = call.getString("idToken");
            String flaskToken = call.getString("flaskToken");
            // Update in-process cache and any active LocationService without calling startForegroundService
            LocationService.updateTokens(idToken, flaskToken);
            call.resolve();
        } catch (Exception e) {
            Log.w(TAG, "updateToken warning: " + e.getMessage());
            call.resolve();
        }
    }

    @PluginMethod
    public void stop(PluginCall call) {
        try {
            ForegroundServiceGuard.clearCachedTokens();
            LocationService.forceStopFromLogout();
            Context ctx = getContext();
            if (ctx != null) {
                Intent intent = new Intent(ctx, LocationService.class);
                ctx.stopService(intent);
            }
            call.resolve();
        } catch (Exception e) {
            Log.w(TAG, "stop LocationService warning: " + e.getMessage());
            call.resolve();
        }
    }

    @PluginMethod
    public void getQueueStatus(PluginCall call) {
        try {
            GpsDatabaseHelper dbHelper = GpsDatabaseHelper.getInstance(getContext());
            int pending = dbHelper.getPendingCount();
            int total = dbHelper.getTotalCount();
            long oldestPendingTime = dbHelper.getOldestPendingCaptureTime();

            JSObject ret = new JSObject();
            ret.put("pendingCount", pending);
            ret.put("totalCount", total);
            ret.put("oldestPendingTime", oldestPendingTime);
            call.resolve(ret);
        } catch (Exception e) {
            call.reject("Failed to query queue status: " + e.getMessage());
        }
    }

    @PluginMethod
    public void bringToFront(PluginCall call) {
        try {
            Context context = getContext();
            String title = call.getString("title", "🚨 Dispatch Alert");
            String text = call.getString("text", "New message received from Dispatch");

            // 1. Wake screen up
            PowerManager pm = (PowerManager) context.getSystemService(Context.POWER_SERVICE);
            if (pm != null) {
                PowerManager.WakeLock wakeLock = pm.newWakeLock(
                    PowerManager.SCREEN_BRIGHT_WAKE_LOCK |
                    PowerManager.ACQUIRE_CAUSES_WAKEUP |
                    PowerManager.ON_AFTER_RELEASE,
                    "wasteroute:dispatch_wake"
                );
                wakeLock.acquire(4000);
            }

            // 2. Bring Activity to Front
            Intent intent = new Intent(context, MainActivity.class);
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_REORDER_TO_FRONT | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            intent.putExtra("openChat", true);
            context.startActivity(intent);

            // 3. Post urgent Heads-Up Notification with FullScreenIntent
            showHeadsUpNotification(context, title, text);

            call.resolve();
        } catch (Exception e) {
            Log.e(TAG, "bringToFront error", e);
            call.reject(e.getMessage());
        }
    }

    private void showHeadsUpNotification(Context context, String title, String text) {
        try {
            NotificationManager manager = (NotificationManager) context.getSystemService(Context.NOTIFICATION_SERVICE);
            if (manager == null) return;

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                NotificationChannel channel = new NotificationChannel(
                    ALERT_CHANNEL_ID,
                    "Dispatch Urgent Alerts",
                    NotificationManager.IMPORTANCE_HIGH
                );
                channel.setDescription("Incoming messages and urgent dispatch notifications");
                channel.enableVibration(true);
                channel.setVibrationPattern(new long[]{0, 400, 150, 400, 150, 400, 150, 800});
                channel.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
                manager.createNotificationChannel(channel);
            }

            Intent notifyIntent = new Intent(context, MainActivity.class);
            notifyIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            notifyIntent.putExtra("openChat", true);

            int flags = PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                flags |= PendingIntent.FLAG_IMMUTABLE;
            }

            PendingIntent pendingIntent = PendingIntent.getActivity(context, 2002, notifyIntent, flags);

            NotificationCompat.Builder builder = new NotificationCompat.Builder(context, ALERT_CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setContentTitle(title)
                .setContentText(text)
                .setStyle(new NotificationCompat.BigTextStyle().bigText(text))
                .setPriority(NotificationCompat.PRIORITY_MAX)
                .setCategory(NotificationCompat.CATEGORY_MESSAGE)
                .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
                .setAutoCancel(true)
                .setContentIntent(pendingIntent)
                .setFullScreenIntent(pendingIntent, true);

            manager.notify(2002, builder.build());
        } catch (Exception e) {
            Log.e(TAG, "showHeadsUpNotification error", e);
        }
    }

    @PluginMethod
    public void checkOverlayPermission(PluginCall call) {
        boolean canDraw = true;
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && getContext() != null) {
                canDraw = Settings.canDrawOverlays(getContext());
            }
        } catch (Exception e) {
            Log.w(TAG, "checkOverlayPermission error: " + e.getMessage());
        }
        JSObject ret = new JSObject();
        ret.put("hasPermission", canDraw);
        call.resolve(ret);
    }

    @PluginMethod
    public void requestOverlayPermission(PluginCall call) {
        try {
            Context ctx = getContext();
            if (ctx != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && !Settings.canDrawOverlays(ctx)) {
                Intent intent = new Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                        Uri.parse("package:" + ctx.getPackageName()));
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                ctx.startActivity(intent);
            }
            call.resolve();
        } catch (Exception e) {
            Log.w(TAG, "requestOverlayPermission error: " + e.getMessage());
            call.reject("Unable to open overlay settings: " + e.getMessage());
        }
    }
}

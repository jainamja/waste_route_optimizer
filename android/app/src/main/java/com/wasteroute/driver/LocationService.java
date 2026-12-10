package com.wasteroute.driver;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.location.Location;
import android.location.LocationManager;
import android.media.Ringtone;
import android.media.RingtoneManager;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.util.Log;

import androidx.annotation.Nullable;
import androidx.core.app.NotificationCompat;
import androidx.core.content.ContextCompat;
import androidx.core.location.LocationManagerCompat;

import com.google.android.gms.location.FusedLocationProviderClient;
import com.google.android.gms.location.LocationCallback;
import com.google.android.gms.location.LocationRequest;
import com.google.android.gms.location.LocationResult;
import com.google.android.gms.location.LocationServices;
import com.google.android.gms.location.Priority;

import org.json.JSONObject;

import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.Locale;
import java.util.Scanner;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicReference;

public class LocationService extends Service {
    private static final String TAG = "LocationService";
    private static volatile LocationService activeInstance = null;

    private static final class PendingRtdbUpdate {
        final String truckId;
        final String driverId;
        final String truckPayload;
        final String driverPayload;

        PendingRtdbUpdate(String truckId, String driverId, String truckPayload, String driverPayload) {
            this.truckId = truckId;
            this.driverId = driverId;
            this.truckPayload = truckPayload;
            this.driverPayload = driverPayload;
        }
    }

    private FusedLocationProviderClient fusedLocationClient;
    private LocationCallback locationCallback;
    private volatile long lastSyncTriggerMs = 0L;
    private String driverId;
    private String truckId;
    private String idToken;
    private String flaskToken;
    private long tokenExpiresAt = 0;
    private final ExecutorService locationExecutor = Executors.newSingleThreadExecutor();
    private final ExecutorService rtdbExecutor = Executors.newSingleThreadExecutor();
    private final AtomicReference<PendingRtdbUpdate> pendingRtdbUpdate = new AtomicReference<>(null);
    private final AtomicBoolean rtdbFlushScheduled = new AtomicBoolean(false);
    private final String CHANNEL_ID = "RouteTrackingChannel";
    private final String ALERT_CHANNEL_ID = "DispatchAlertChannel";

    private volatile boolean isRunning = true;
    private volatile boolean isForegroundStarted = false;
    private volatile long serviceStartTimeMs = 0L;
    private volatile long lastLiveFixTimeMs = 0L;
    private volatile double lastLiveLat = Double.NaN;
    private volatile double lastLiveLng = Double.NaN;
    private volatile float lastLiveAccuracy = 0.0f;
    private volatile String lastProvider = null;
    private volatile String lastRejectionReason = null;
    private volatile boolean needsLiveRecoverySync = true;
    private long lastProcessedAlertTime = 0;
    private boolean alertPollingStarted = false;
    private boolean heartbeatStarted = false;
    private volatile Thread heartbeatThread = null;
    private volatile Thread alertPollingThread = null;

    private GpsDatabaseHelper dbHelper;
    private GpsAccuracyValidator accuracyValidator;
    private GpsSyncManager syncManager;
    private NotificationManager notificationManager;
    private LocationManager locationManager;

    /**
     * Safely updates tokens in memory and in any currently active LocationService
     * without launching a foreground service from background or non-tracking state.
     */
    public static void updateTokens(String newIdToken, String newFlaskToken) {
        ForegroundServiceGuard.updateCachedTokens(newIdToken, newFlaskToken);
        LocationService instance = activeInstance;
        if (instance != null) {
            if (ForegroundServiceGuard.isNonEmpty(newIdToken)) {
                instance.idToken = newIdToken;
                instance.tokenExpiresAt = ForegroundServiceGuard.getCachedTokenExpiresAt();
            }
            if (ForegroundServiceGuard.isNonEmpty(newFlaskToken)) {
                instance.flaskToken = newFlaskToken;
            }
            if (instance.syncManager != null) {
                instance.syncManager.triggerSync();
            }
        }
    }

    /**
     * Stops active tracking threads, location updates, sync manager, and foreground service
     * without clearing driver login credentials (used when the final stop of a route completes).
     */
    public static void stopTrackingOnly() {
        LocationService instance = activeInstance;
        if (instance != null) {
            instance.isRunning = false;
            instance.isForegroundStarted = false;
            if (instance.syncManager != null) {
                instance.syncManager.unregister();
            }
            if (instance.fusedLocationClient != null && instance.locationCallback != null) {
                try {
                    instance.fusedLocationClient.removeLocationUpdates(instance.locationCallback);
                } catch (Exception ignored) {}
                instance.locationCallback = null;
            }
            if (instance.heartbeatThread != null) {
                instance.heartbeatThread.interrupt();
            }
            if (instance.alertPollingThread != null) {
                instance.alertPollingThread.interrupt();
            }
            try {
                instance.stopForeground(STOP_FOREGROUND_REMOVE);
            } catch (Exception ignored) {}
            try {
                instance.stopSelf();
            } catch (Exception ignored) {}
        }
    }

    /**
     * Immediately halts all active tracking threads, listeners, tokens, and sync timers on explicit logout.
     */
    public static void forceStopFromLogout() {
        ForegroundServiceGuard.clearCachedTokens();
        LocationService instance = activeInstance;
        if (instance != null) {
            instance.flaskToken = null;
            instance.idToken = null;
            instance.tokenExpiresAt = 0L;
        }
        stopTrackingOnly();
    }

    @Override
    public void onCreate() {
        super.onCreate();
        activeInstance = this;
        idToken = ForegroundServiceGuard.getCachedIdToken();
        flaskToken = ForegroundServiceGuard.getCachedFlaskToken();
        tokenExpiresAt = ForegroundServiceGuard.getCachedTokenExpiresAt();

        fusedLocationClient = LocationServices.getFusedLocationProviderClient(this);
        serviceStartTimeMs = System.currentTimeMillis();
        lastProcessedAlertTime = serviceStartTimeMs;

        dbHelper = GpsDatabaseHelper.getInstance(this);
        accuracyValidator = new GpsAccuracyValidator();
        notificationManager = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        locationManager = (LocationManager) getSystemService(Context.LOCATION_SERVICE);

        syncManager = new GpsSyncManager(this, dbHelper, new GpsSyncManager.TokenProvider() {
            @Override
            public String getFlaskToken() {
                return flaskToken;
            }

            @Override
            public String getFirebaseIdToken() {
                return idToken;
            }

            @Override
            public void refreshTokens() {
                ensureIdToken();
            }
        });
    }

    private boolean hasLocationPermission() {
        return ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
                || ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    @SuppressLint("MissingPermission")
    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : null;
        if (intent != null) {
            if (intent.hasExtra("idToken")) {
                String t = intent.getStringExtra("idToken");
                if (ForegroundServiceGuard.isNonEmpty(t)) {
                    idToken = t;
                    tokenExpiresAt = System.currentTimeMillis() + 3300 * 1000;
                    ForegroundServiceGuard.updateCachedTokens(t, null);
                }
            }
            if (intent.hasExtra("flaskToken")) {
                String ft = intent.getStringExtra("flaskToken");
                if (ForegroundServiceGuard.isNonEmpty(ft)) {
                    flaskToken = ft;
                    ForegroundServiceGuard.updateCachedTokens(null, ft);
                }
            }
            if (!ForegroundServiceGuard.ACTION_UPDATE_TOKEN.equals(action)) {
                if (intent.hasExtra("driverId")) driverId = intent.getStringExtra("driverId");
                if (intent.hasExtra("truckId")) truckId = intent.getStringExtra("truckId");
            }
        }
        if (driverId == null && truckId != null) driverId = truckId;
        if (truckId == null && driverId != null) truckId = driverId;

        boolean hasTarget = ForegroundServiceGuard.isNonEmpty(driverId) || ForegroundServiceGuard.isNonEmpty(truckId);
        ForegroundServiceGuard.StartDirective directive = ForegroundServiceGuard.evaluateStartDirective(
                action, hasLocationPermission(), hasTarget, isForegroundStarted);

        if (directive == ForegroundServiceGuard.StartDirective.UPDATE_TOKEN_ONLY) {
            Log.i(TAG, "LocationService received token update while active");
            if (locationCallback == null && hasLocationPermission()) {
                startLocationUpdates();
            }
            if (syncManager != null) {
                syncManager.triggerSync();
            }
            return START_NOT_STICKY;
        }

        if (directive != ForegroundServiceGuard.StartDirective.START_TRACKING) {
            Log.w(TAG, "Stopping LocationService safely due to directive: " + directive);
            stopSelf();
            return START_NOT_STICKY;
        }

        createNotificationChannels();

        Intent notificationIntent = new Intent(this, MainActivity.class);
        PendingIntent pendingIntent = PendingIntent.getActivity(this,
                0, notificationIntent, PendingIntent.FLAG_IMMUTABLE);

        Notification notification = new NotificationCompat.Builder(this, CHANNEL_ID)
                .setContentTitle("🚚 Route tracking active")
                .setContentText("Your location is being shared with the fleet dashboard.")
                .setSmallIcon(android.R.drawable.ic_menu_mylocation)
                .setContentIntent(pendingIntent)
                .setOngoing(true)
                .setPriority(NotificationCompat.PRIORITY_LOW)
                .build();

        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(1, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION);
            } else {
                startForeground(1, notification);
            }
            isForegroundStarted = true;
        } catch (Exception fgsEx) {
            Log.e(TAG, "Unable to enter foreground for LocationService: " + fgsEx.getMessage(), fgsEx);
            stopSelf();
            return START_NOT_STICKY;
        }

        startLocationUpdates();

        if (!alertPollingStarted) {
            alertPollingStarted = true;
            startAlertPolling();
        }

        if (!heartbeatStarted) {
            heartbeatStarted = true;
            startHeartbeatLoop();
        }

        if (syncManager != null) {
            syncManager.triggerSync();
        }

        return START_NOT_STICKY;
    }

    private void startHeartbeatLoop() {
        heartbeatThread = new Thread(() -> {
            while (isRunning) {
                try {
                    long ageSinceLive = System.currentTimeMillis() - lastLiveFixTimeMs;
                    boolean permOk = hasLocationPermission();
                    boolean locEnabled = true;
                    try {
                        if (locationManager != null) {
                            locEnabled = LocationManagerCompat.isLocationEnabled(locationManager);
                        }
                    } catch (Exception ignored) {}

                    if (!permOk) {
                        Log.w(TAG, "[GPS_DIAG] Heartbeat: permission=DENIED");
                        needsLiveRecoverySync = true;
                        sendHeartbeatToBackend("online", false, "denied", "Location permission missing", null, null, null, null);
                    } else if (!locEnabled) {
                        Log.w(TAG, "[GPS_DIAG] Heartbeat: permission=GRANTED, deviceLocation=DISABLED");
                        needsLiveRecoverySync = true;
                        sendHeartbeatToBackend("online", false, "granted", "Device location disabled", null, null, null, null);
                    } else if (lastLiveFixTimeMs > 0L && ageSinceLive <= 105_000L) {
                        // Gently request a fresh fix only after >45s without movement updates inside the 120s window.
                        if (ageSinceLive > 45_000L && fusedLocationClient != null) {
                            requestSingleRecoveryLocationFix();
                        }
                        if (!Double.isNaN(lastLiveLat) && !Double.isNaN(lastLiveLng)) {
                            Log.d(TAG, String.format(Locale.US, "[GPS_DIAG] Heartbeat keepalive: provider=%s, fixAgeMs=%d, acc=%.1fm, queuePending=%d",
                                    lastProvider != null ? lastProvider : "fused", ageSinceLive, lastLiveAccuracy, dbHelper != null ? dbHelper.getPendingCount() : 0));
                            sendHeartbeatToBackend("online", true, "granted", null, lastLiveLat, lastLiveLng, lastLiveAccuracy, lastLiveFixTimeMs);
                        }
                    } else {
                        if (fusedLocationClient != null) {
                            requestSingleRecoveryLocationFix();
                        }
                        String diagErr = lastRejectionReason != null ? lastRejectionReason : "Waiting for GPS satellite fix";
                        Log.w(TAG, String.format(Locale.US, "[GPS_DIAG] Heartbeat waiting: permOk=%b, locEnabled=%b, fixAgeMs=%d, reason=%s, queuePending=%d",
                                permOk, locEnabled, lastLiveFixTimeMs > 0L ? ageSinceLive : -1L, diagErr, dbHelper != null ? dbHelper.getPendingCount() : 0));
                        if (lastLiveFixTimeMs > 0L || (System.currentTimeMillis() - serviceStartTimeMs) > 20_000L) {
                            needsLiveRecoverySync = true;
                            sendHeartbeatToBackend("online", false, "granted", diagErr, null, null, null, null);
                        }
                    }
                    Thread.sleep(20_000L);
                } catch (InterruptedException ie) {
                    break;
                } catch (Exception e) {
                    Log.w(TAG, "Heartbeat loop warning: " + e.getMessage());
                    try { Thread.sleep(15_000L); } catch (Exception ignored) {}
                }
            }
        });
        heartbeatThread.start();
    }

    @SuppressLint("MissingPermission")
    private void requestSingleRecoveryLocationFix() {
        if (fusedLocationClient == null || !hasLocationPermission()) return;
        try {
            fusedLocationClient.getCurrentLocation(Priority.PRIORITY_HIGH_ACCURACY, null)
                    .addOnSuccessListener(loc -> {
                        if (loc != null) {
                            processIncomingLocation(loc);
                        } else {
                            try {
                                fusedLocationClient.getCurrentLocation(Priority.PRIORITY_BALANCED_POWER_ACCURACY, null)
                                        .addOnSuccessListener(fallbackLoc -> {
                                            if (fallbackLoc != null) processIncomingLocation(fallbackLoc);
                                        });
                            } catch (SecurityException ignored) {}
                        }
                    });
        } catch (SecurityException ignored) {}
    }

    private void updateForegroundNotification(boolean isWeak) {
        try {
            int pending = dbHelper != null ? dbHelper.getPendingCount() : 0;
            String text;
            if (syncManager != null && !syncManager.isConnected()) {
                text = "Offline tracking: " + pending + " GPS fixes queued locally";
            } else if (pending > 0) {
                text = "Syncing queue: " + pending + " fixes uploading...";
            } else if (isWeak) {
                text = "Route tracking active (Weak GPS)";
            } else {
                text = "Route tracking active • Location stream operational";
            }

            Intent notificationIntent = new Intent(this, MainActivity.class);
            PendingIntent pendingIntent = PendingIntent.getActivity(this,
                    0, notificationIntent, PendingIntent.FLAG_IMMUTABLE);

            Notification notification = new NotificationCompat.Builder(this, CHANNEL_ID)
                    .setContentTitle("🚚 TrashTrekyx Live Route Tracking")
                    .setContentText(text)
                    .setSmallIcon(android.R.drawable.ic_menu_mylocation)
                    .setContentIntent(pendingIntent)
                    .setOngoing(true)
                    .setPriority(NotificationCompat.PRIORITY_LOW)
                    .build();

            if (notificationManager != null) {
                notificationManager.notify(1, notification);
            }
        } catch (Exception ignored) {}
    }

    private void startAlertPolling() {
        alertPollingThread = new Thread(() -> {
            Log.i(TAG, "Started native background alert polling thread for truck: " + truckId);
            while (isRunning) {
                try {
                    checkIncomingAlerts();
                    Thread.sleep(1500); // Check every 1.5s
                } catch (InterruptedException e) {
                    break;
                } catch (Exception e) {
                    Log.w(TAG, "checkIncomingAlerts exception: " + e.getMessage());
                    try { Thread.sleep(3000); } catch (Exception ignored) {}
                }
            }
        });
        alertPollingThread.start();
    }

    private void checkIncomingAlerts() {
        final String effectiveTruckId = truckId != null ? truckId : driverId;
        if (effectiveTruckId == null) return;

        ensureIdToken();
        if (idToken == null || idToken.isEmpty()) return;

        String urlStr = "https://wasteroutelive-default-rtdb.firebaseio.com/trucks/" + effectiveTruckId + "/latest_alert.json?auth=" + idToken;
        String responseStr = getFromFirebase(urlStr);
        if (responseStr == null || responseStr.trim().isEmpty() || responseStr.trim().equals("null")) {
            return;
        }

        try {
            JSONObject obj = new JSONObject(responseStr);
            boolean read = obj.optBoolean("read", false);
            long timestamp = obj.optLong("timestamp", 0);
            String text = obj.optString("text", "New message from Dispatch");

            if (!read && timestamp > lastProcessedAlertTime) {
                lastProcessedAlertTime = timestamp;
                Log.i(TAG, "🚨 NEW ALERT DETECTED IN BACKGROUND: " + text);

                // Mark read in latest_alert so it doesn't loop
                patchToFirebase("https://wasteroutelive-default-rtdb.firebaseio.com/trucks/" + effectiveTruckId + "/latest_alert.json?auth=" + idToken, "{\"read\":true}");

                // Wake device, play sound, vibrate, and launch MainActivity
                wakeScreenAndLaunchApp(text);
            }
        } catch (Exception e) {
            Log.e(TAG, "Error parsing latest_alert", e);
        }
    }

    private void wakeScreenAndLaunchApp(String text) {
        try {
            // 1. Wake screen up
            PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
            if (pm != null) {
                @SuppressWarnings("deprecation")
                PowerManager.WakeLock wakeLock = pm.newWakeLock(
                    PowerManager.SCREEN_BRIGHT_WAKE_LOCK |
                    PowerManager.ACQUIRE_CAUSES_WAKEUP |
                    PowerManager.ON_AFTER_RELEASE,
                    "wasteroute:dispatch_wake"
                );
                wakeLock.acquire(5000);
            }

            // 2. Play native alert audio for 3.6s
            playNativeUrgentAlertSound();

            // 3. Vibrate phone
            Vibrator vibrator = (Vibrator) getSystemService(Context.VIBRATOR_SERVICE);
            if (vibrator != null) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    vibrator.vibrate(VibrationEffect.createWaveform(new long[]{0, 400, 150, 400, 150, 400, 150, 800, 200, 900}, -1));
                } else {
                    vibrator.vibrate(new long[]{0, 400, 150, 400, 150, 400, 150, 800, 200, 900}, -1);
                }
            }

            // 4. Launch MainActivity
            Intent launchIntent = new Intent(this, MainActivity.class);
            launchIntent.addFlags(
                Intent.FLAG_ACTIVITY_NEW_TASK |
                Intent.FLAG_ACTIVITY_REORDER_TO_FRONT |
                Intent.FLAG_ACTIVITY_SINGLE_TOP |
                Intent.FLAG_ACTIVITY_CLEAR_TOP
            );
            launchIntent.putExtra("openChat", true);
            launchIntent.putExtra("alertText", text);
            startActivity(launchIntent);

            // 5. Post high-priority Heads-Up Notification with FullScreenIntent
            showUrgentHeadsUpNotification(text);

        } catch (Exception e) {
            Log.e(TAG, "wakeScreenAndLaunchApp error", e);
        }
    }

    private void playNativeUrgentAlertSound() {
        try {
            Uri soundUri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION);
            if (soundUri == null) soundUri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM);
            final Ringtone ringtone = RingtoneManager.getRingtone(getApplicationContext(), soundUri);
            if (ringtone != null) {
                ringtone.play();
                new Handler(Looper.getMainLooper()).postDelayed(() -> {
                    try {
                        if (ringtone.isPlaying()) ringtone.stop();
                    } catch (Exception ignored) {}
                }, 3600);
            }
        } catch (Exception e) {
            Log.w(TAG, "playNativeUrgentAlertSound error: " + e.getMessage());
        }
    }

    private void showUrgentHeadsUpNotification(String text) {
        try {
            NotificationManager manager = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            if (manager == null) return;

            Intent notifyIntent = new Intent(this, MainActivity.class);
            notifyIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            notifyIntent.putExtra("openChat", true);

            int flags = PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                flags |= PendingIntent.FLAG_IMMUTABLE;
            }

            PendingIntent pendingIntent = PendingIntent.getActivity(this, 3001, notifyIntent, flags);

            NotificationCompat.Builder builder = new NotificationCompat.Builder(this, ALERT_CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setContentTitle("🚨 Message from Dispatch")
                .setContentText(text)
                .setStyle(new NotificationCompat.BigTextStyle().bigText(text))
                .setPriority(NotificationCompat.PRIORITY_MAX)
                .setCategory(NotificationCompat.CATEGORY_ALARM)
                .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
                .setAutoCancel(true)
                .setContentIntent(pendingIntent)
                .setFullScreenIntent(pendingIntent, true);

            manager.notify(3001, builder.build());
        } catch (Exception e) {
            Log.e(TAG, "showUrgentHeadsUpNotification error: " + e.getMessage());
        }
    }

    private String getFromFirebase(String urlStr) {
        try {
            URL url = new URL(urlStr);
            HttpURLConnection conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(3000);
            conn.setReadTimeout(3000);

            int code = conn.getResponseCode();
            if (code == 401) {
                idToken = null; // refresh next time
                conn.disconnect();
                return null;
            }
            if (code == 200) {
                try (InputStream is = conn.getInputStream();
                     Scanner scanner = new Scanner(is, "UTF-8").useDelimiter("\\A")) {
                    String res = scanner.hasNext() ? scanner.next() : "";
                    conn.disconnect();
                    return res;
                }
            }
            conn.disconnect();
        } catch (Exception ignored) {}
        return null;
    }

    @SuppressLint("MissingPermission")
    private void startLocationUpdates() {
        if (locationCallback != null) {
            return;
        }
        boolean permOk = hasLocationPermission();
        boolean locEnabled = true;
        boolean gpsProv = false;
        boolean netProv = false;
        try {
            if (locationManager != null) {
                locEnabled = LocationManagerCompat.isLocationEnabled(locationManager);
                gpsProv = locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER);
                netProv = locationManager.isProviderEnabled(LocationManager.NETWORK_PROVIDER);
            }
        } catch (Exception ignored) {}
        Log.i(TAG, String.format(Locale.US,
                "[GPS_DIAG] startLocationUpdates: permOk=%b, locEnabled=%b, gpsProvider=%b, netProvider=%b, truckId=%s, driverId=%s",
                permOk, locEnabled, gpsProv, netProv, truckId, driverId));
        if (!permOk) {
            Log.w(TAG, "Cannot start location updates: location permission missing");
            return;
        }

        // Single reliable Fused Location Provider pipeline with sensible 5s/3s cadence (avoids duplicate provider bursts & excess battery drain)
        LocationRequest locationRequest = new LocationRequest.Builder(Priority.PRIORITY_HIGH_ACCURACY, 5000)
                .setMinUpdateIntervalMillis(3000)
                .setMaxUpdateDelayMillis(8000)
                .setMinUpdateDistanceMeters(0.0f)
                .build();

        LocationCallback callback = new LocationCallback() {
            @Override
            public void onLocationResult(LocationResult locationResult) {
                if (locationResult == null) return;
                Location latest = locationResult.getLastLocation();
                if (latest != null) {
                    processIncomingLocation(latest);
                }
            }
        };

        try {
            fusedLocationClient.requestLocationUpdates(locationRequest, callback, Looper.getMainLooper());
            locationCallback = callback;
            // Seed immediately from last location / current fix so stationary devices don't wait
            fusedLocationClient.getLastLocation().addOnSuccessListener(loc -> {
                if (loc != null) processIncomingLocation(loc);
            });
            fusedLocationClient.getCurrentLocation(Priority.PRIORITY_HIGH_ACCURACY, null)
                    .addOnSuccessListener(loc -> {
                        if (loc != null) processIncomingLocation(loc);
                    });
        } catch (SecurityException se) {
            Log.e(TAG, "SecurityException requesting location updates", se);
            locationCallback = null;
            stopSelf();
        } catch (Exception e) {
            Log.e(TAG, "Exception requesting location updates", e);
            locationCallback = null;
        }
    }

    private void processIncomingLocation(Location loc) {
        if (loc == null) return;
        if (driverId == null && truckId == null) return;

        final String effectiveDriverId = driverId != null ? driverId : truckId;
        final String effectiveTruckId = truckId != null ? truckId : driverId;

        locationExecutor.execute(() -> {
            try {
                long wallNow = System.currentTimeMillis();
                long rawLocTime = loc.getTime();
                // Normalize HAL/clock drift slightly ahead of wall clock so valid fixes aren't discarded as future timestamps
                long captureTime = (rawLocTime > 0L)
                        ? ((rawLocTime <= wallNow + 10_000L) ? Math.min(rawLocTime, wallNow) : rawLocTime)
                        : wallNow;
                float rawAcc = loc.hasAccuracy() ? loc.getAccuracy() : 0.0f;
                float rawSpd = loc.hasSpeed() ? loc.getSpeed() : 0.0f;
                float rawBrg = loc.hasBearing() ? loc.getBearing() : 0.0f;
                String providerName = loc.getProvider() != null ? loc.getProvider() : "fused";

                // 1. Accuracy and Reasonableness Validation
                GpsAccuracyValidator.ValidationResult result = accuracyValidator.validate(
                        loc.getLatitude(), loc.getLongitude(), rawAcc, rawSpd, rawBrg, captureTime, providerName);
                int pendingQueue = dbHelper != null ? dbHelper.getPendingCount() : 0;
                if (!result.isValid) {
                    lastRejectionReason = "Rejected: " + result.reason;
                    Log.w(TAG, String.format(Locale.US,
                            "[GPS_DIAG] Rejected fix: provider=%s, acc=%.1fm, reason=%s, queuePending=%d",
                            providerName, rawAcc, result.reason, pendingQueue));
                    return;
                }

                // 2. Normalize metrics & persist to Durable SQLite Queue BEFORE Network Attempt
                float speedKmh = Math.min(Math.max(0.0f, rawSpd) * 3.6f, 300.0f);
                float normHeading = ((rawBrg % 360.0f) + 360.0f) % 360.0f;
                float normAccuracy = Math.max(0.0f, rawAcc);

                GpsRecord record = new GpsRecord();
                record.driverId = effectiveDriverId;
                record.truckId = effectiveTruckId;
                record.assignmentId = effectiveTruckId;
                record.latitude = loc.getLatitude();
                record.longitude = loc.getLongitude();
                record.accuracy = normAccuracy;
                record.speed = speedKmh;
                record.bearing = normHeading;
                record.provider = providerName;
                record.captureTime = captureTime;

                dbHelper.insert(record);

                // 3. Update persistent notification with status
                updateForegroundNotification(result.isWeakAccuracy);

                if (result.isLiveEligible) {
                    lastLiveFixTimeMs = captureTime;
                    lastLiveLat = loc.getLatitude();
                    lastLiveLng = loc.getLongitude();
                    lastLiveAccuracy = normAccuracy;
                    lastProvider = providerName;
                    lastRejectionReason = null;
                    Log.d(TAG, String.format(Locale.US,
                            "[GPS_DIAG] Accepted live fix: provider=%s, acc=%.1fm, ageMs=%d, status=%s, queuePending=%d",
                            providerName, normAccuracy, Math.max(0L, wallNow - captureTime), result.status, pendingQueue));
                    if (syncManager == null || syncManager.isConnected()) {
                        String truckPayload = String.format(Locale.US,
                                "{\"currentLat\": %.6f, \"currentLng\": %.6f, \"lat\": %.6f, \"lng\": %.6f, \"speed\": %.1f, \"heading\": %.1f, \"accuracy\": %.1f, \"lastUpdated\": %d, \"timestamp\": %d, \"status\": \"online\"}",
                                loc.getLatitude(), loc.getLongitude(),
                                loc.getLatitude(), loc.getLongitude(),
                                speedKmh, normHeading, normAccuracy,
                                captureTime, captureTime);

                        String driverPayload = String.format(Locale.US,
                                "{\"currentLat\": %.6f, \"currentLng\": %.6f, \"speed\": %.1f, \"heading\": %.1f, \"accuracy\": %.1f, \"lastUpdated\": %d, \"timestamp\": %d, \"status\": \"online\"}",
                                loc.getLatitude(), loc.getLongitude(),
                                speedKmh, normHeading, normAccuracy,
                                captureTime, captureTime);

                        // Latest-wins non-blocking RTDB dispatch so newer fixes never wait behind slow network I/O
                        pendingRtdbUpdate.set(new PendingRtdbUpdate(effectiveTruckId, effectiveDriverId, truckPayload, driverPayload));
                        if (rtdbFlushScheduled.compareAndSet(false, true)) {
                            rtdbExecutor.execute(this::flushLatestRtdbUpdate);
                        }
                    }
                } else {
                    lastRejectionReason = result.status + ": " + result.reason;
                    Log.i(TAG, "[GPS_DIAG] Queued non-live GPS fix (" + result.status + "): " + result.reason + ", queuePending=" + pendingQueue);
                    // Only report unavailable heartbeat if no recent fresh live fix is still active
                    long liveAgeMs = lastLiveFixTimeMs > 0L ? (wallNow - lastLiveFixTimeMs) : Long.MAX_VALUE;
                    if (lastLiveFixTimeMs == 0L || liveAgeMs > 105_000L) {
                        needsLiveRecoverySync = true;
                        sendHeartbeatToBackend("online", false, "granted", lastRejectionReason,
                                null, null, normAccuracy, null);
                    }
                }

                // 5. Trigger batched background synchronization immediately on live recovery or every >= 5s
                boolean triggerImmediateRecovery = result.isLiveEligible && needsLiveRecoverySync;
                if (syncManager != null && (triggerImmediateRecovery || (wallNow - lastSyncTriggerMs >= 5000L))) {
                    if (result.isLiveEligible) {
                        needsLiveRecoverySync = false;
                    }
                    lastSyncTriggerMs = wallNow;
                    syncManager.triggerSync();
                }

            } catch (Exception e) {
                Log.e(TAG, "processIncomingLocation error", e);
            }
        });
    }

    private void flushLatestRtdbUpdate() {
        try {
            PendingRtdbUpdate next;
            while ((next = pendingRtdbUpdate.getAndSet(null)) != null && isRunning) {
                if (syncManager != null && !syncManager.isConnected()) {
                    break;
                }
                ensureIdToken();
                if (idToken != null && !idToken.isEmpty()) {
                    patchToFirebaseWithRefresh("https://wasteroutelive-default-rtdb.firebaseio.com/trucks/" + next.truckId, next.truckPayload);
                    if (next.driverId != null && !next.driverId.isEmpty()) {
                        patchToFirebaseWithRefresh("https://wasteroutelive-default-rtdb.firebaseio.com/driver_locations/" + next.driverId, next.driverPayload);
                    }
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "flushLatestRtdbUpdate error: " + e.getMessage());
        } finally {
            rtdbFlushScheduled.set(false);
            if (pendingRtdbUpdate.get() != null && isRunning && rtdbFlushScheduled.compareAndSet(false, true)) {
                rtdbExecutor.execute(this::flushLatestRtdbUpdate);
            }
        }
    }

    private void patchToFirebaseWithRefresh(String baseNodeUrl, String jsonPayload) {
        if (baseNodeUrl == null || idToken == null || idToken.isEmpty()) return;
        int code = patchToFirebase(baseNodeUrl + ".json?auth=" + idToken, jsonPayload);
        if (code == 401 || code == 403) {
            idToken = null;
            tokenExpiresAt = 0;
            ensureIdToken();
            if (idToken != null && !idToken.isEmpty()) {
                patchToFirebase(baseNodeUrl + ".json?auth=" + idToken, jsonPayload);
            }
        }
    }

    private int patchToFirebase(String urlStr, String jsonPayload) {
        int code = -1;
        HttpURLConnection conn = null;
        boolean closeConn = false;
        try {
            URL url = new URL(urlStr);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("PATCH");
            conn.setRequestProperty("Content-Type", "application/json");
            conn.setRequestProperty("Connection", "keep-alive");
            conn.setConnectTimeout(3000);
            conn.setReadTimeout(3000);
            conn.setDoOutput(true);

            try (OutputStream os = conn.getOutputStream()) {
                byte[] input = jsonPayload.getBytes("utf-8");
                os.write(input, 0, input.length);
            }

            code = conn.getResponseCode();
            if (code == 401 || code == 403) {
                Log.w(TAG, "[GPS_DIAG] Firebase RTDB " + code + " Unauthorized/Forbidden - refreshing token");
                idToken = null;
                tokenExpiresAt = 0;
                closeConn = true;
            } else if (code >= 200 && code < 300) {
                try (InputStream is = conn.getInputStream()) {
                    byte[] buf = new byte[256];
                    while (is.read(buf) != -1) {}
                } catch (Exception ignored) {}
                Log.d(TAG, "[GPS_DIAG] Firebase PATCH success: " + code);
            } else {
                closeConn = true;
                Log.w(TAG, "[GPS_DIAG] Firebase PATCH failed HTTP " + code);
            }
        } catch (Exception e) {
            closeConn = true;
            Log.e(TAG, "patchToFirebase exception: " + e.getMessage());
        } finally {
            if (conn != null && closeConn) conn.disconnect();
        }
        return code;
    }

    private void sendHeartbeatToBackend(
            String statusStr,
            boolean locationAvailable,
            String gpsPermission,
            String gpsError,
            Double lat,
            Double lng,
            Float accuracy,
            Long captureTimeMs
    ) {
        sendHeartbeatToBackendWithToken(flaskToken, statusStr, locationAvailable, gpsPermission, gpsError, lat, lng, accuracy, captureTimeMs);
    }

    private void sendHeartbeatToBackendWithToken(
            String authFlaskToken,
            String statusStr,
            boolean locationAvailable,
            String gpsPermission,
            String gpsError,
            Double lat,
            Double lng,
            Float accuracy,
            Long captureTimeMs
    ) {
        if (authFlaskToken == null || authFlaskToken.isEmpty()) return;
        HttpURLConnection conn = null;
        try {
            JSONObject body = new JSONObject();
            if (truckId != null && !truckId.isEmpty()) {
                try { body.put("truck_id", Integer.parseInt(truckId)); } catch (NumberFormatException ignored) {}
            }
            if (driverId != null && !driverId.isEmpty()) {
                try { body.put("driver_id", Integer.parseInt(driverId)); } catch (NumberFormatException ignored) {}
            }
            body.put("status", statusStr != null ? statusStr : "online");
            body.put("location_available", locationAvailable);
            if (gpsPermission != null) body.put("gps_permission", gpsPermission);
            if (gpsError != null) body.put("gps_error", gpsError);
            if (lat != null && lng != null) {
                body.put("latitude", lat);
                body.put("longitude", lng);
                if (captureTimeMs != null && captureTimeMs > 0L) {
                    body.put("capture_time", captureTimeMs.longValue());
                }
            }
            if (accuracy != null) body.put("accuracy", accuracy);
            if (lastProvider != null) body.put("provider", lastProvider);

            URL url = new URL("https://waste-route-optimizer-190z.onrender.com/api/driver/heartbeat");
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("POST");
            conn.setRequestProperty("Content-Type", "application/json");
            conn.setRequestProperty("Authorization", "Bearer " + authFlaskToken);
            conn.setConnectTimeout(4000);
            conn.setReadTimeout(4000);
            conn.setDoOutput(true);

            try (OutputStream os = conn.getOutputStream()) {
                os.write(body.toString().getBytes("utf-8"));
            }
            int code = conn.getResponseCode();
            if (code >= 400) {
                Log.w(TAG, "[GPS_DIAG] Backend heartbeat (" + statusStr + ", locAvail=" + locationAvailable + ") -> HTTP " + code);
            } else {
                Log.d(TAG, "[GPS_DIAG] Backend heartbeat (" + statusStr + ", locAvail=" + locationAvailable + ") -> HTTP " + code);
                if (!"offline".equalsIgnoreCase(statusStr)) {
                    try (InputStream is = conn.getInputStream();
                         java.util.Scanner sc = new java.util.Scanner(is, "UTF-8").useDelimiter("\\A")) {
                        String respStr = sc.hasNext() ? sc.next() : "";
                        if (respStr.contains("\"route_completed\":true") || respStr.contains("\"route_completed\": true")) {
                            Log.i(TAG, "[AUTO-OFFLINE] Backend confirmed route completed; stopping LocationService tracking.");
                            stopTrackingOnly();
                        }
                    } catch (Exception ignored) {}
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "Backend heartbeat error: " + e.getMessage());
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private synchronized void ensureIdToken() {
        if (idToken != null && !idToken.isEmpty() && System.currentTimeMillis() < tokenExpiresAt) {
            return;
        }

        // Secure refresh: Request a verified custom token from Flask backend using driver auth credentials
        if (flaskToken != null && !flaskToken.isEmpty()) {
            try {
                URL backendUrl = new URL("https://waste-route-optimizer-190z.onrender.com/api/firebase_custom_token");
                HttpURLConnection bConn = (HttpURLConnection) backendUrl.openConnection();
                bConn.setRequestMethod("GET");
                bConn.setRequestProperty("Authorization", "Bearer " + flaskToken);
                bConn.setRequestProperty("Connection", "keep-alive");
                bConn.setConnectTimeout(4000);
                bConn.setReadTimeout(4000);

                int bCode = bConn.getResponseCode();
                if (bCode == 200) {
                    try (InputStream is = bConn.getInputStream();
                         Scanner s = new Scanner(is, "UTF-8").useDelimiter("\\A")) {
                        String bResp = s.hasNext() ? s.next() : "";
                        JSONObject bObj = new JSONObject(bResp);
                        String customToken = bObj.optString("firebase_custom_token", "");

                        if (!customToken.isEmpty()) {
                            // Exchange custom token for Google ID token containing verified claims
                            URL authUrl = new URL("https://identitytoolkit.googleapis.com/v1/accounts:signInWithCustomToken?key=AIzaSyAhLnjh0gRa2pf29G90zr-6AMcjLjbQpPg");
                            HttpURLConnection aConn = (HttpURLConnection) authUrl.openConnection();
                            aConn.setRequestMethod("POST");
                            aConn.setRequestProperty("Content-Type", "application/json");
                            aConn.setConnectTimeout(5000);
                            aConn.setReadTimeout(5000);
                            aConn.setDoOutput(true);

                            JSONObject exchangeReq = new JSONObject();
                            exchangeReq.put("token", customToken);
                            exchangeReq.put("returnSecureToken", true);

                            try (OutputStream os = aConn.getOutputStream()) {
                                os.write(exchangeReq.toString().getBytes("utf-8"));
                            }

                            int aCode = aConn.getResponseCode();
                            if (aCode == 200) {
                                try (InputStream ais = aConn.getInputStream();
                                     Scanner as = new Scanner(ais, "UTF-8").useDelimiter("\\A")) {
                                    String aResp = as.hasNext() ? as.next() : "";
                                    JSONObject aObj = new JSONObject(aResp);
                                    idToken = aObj.getString("idToken");
                                    long expiresInSec = aObj.optLong("expiresIn", 3600);
                                    tokenExpiresAt = System.currentTimeMillis() + (expiresInSec - 180) * 1000;
                                    Log.i(TAG, "Acquired fresh verified Firebase custom ID token, expires in " + expiresInSec + "s");
                                    bConn.disconnect();
                                    aConn.disconnect();
                                    return;
                                }
                            }
                            aConn.disconnect();
                        }
                    }
                }
                bConn.disconnect();
            } catch (Exception e) {
                Log.w(TAG, "Failed to refresh custom token via backend: " + e.getMessage());
            }
        }

        Log.w(TAG, "No valid ID token or flaskToken available - waiting for webview update");
    }

    private void createNotificationChannels() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationManager manager = getSystemService(NotificationManager.class);
            if (manager == null) return;

            // Route tracking service channel
            NotificationChannel serviceChannel = new NotificationChannel(
                    CHANNEL_ID,
                    "Route Tracking",
                    NotificationManager.IMPORTANCE_LOW
            );
            manager.createNotificationChannel(serviceChannel);

            // Dispatch alert high priority channel
            NotificationChannel alertChannel = new NotificationChannel(
                    ALERT_CHANNEL_ID,
                    "Dispatch Urgent Alerts",
                    NotificationManager.IMPORTANCE_HIGH
            );
            alertChannel.setDescription("Incoming messages and urgent dispatch notifications");
            alertChannel.enableVibration(true);
            alertChannel.setVibrationPattern(new long[]{0, 400, 150, 400, 150, 400, 150, 800, 200, 900});
            alertChannel.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
            alertChannel.setBypassDnd(true);
            manager.createNotificationChannel(alertChannel);
        }
    }

    @Override
    public void onDestroy() {
        super.onDestroy();
        isRunning = false;
        isForegroundStarted = false;
        if (activeInstance == this) {
            activeInstance = null;
        }

        if (heartbeatThread != null) {
            heartbeatThread.interrupt();
            heartbeatThread = null;
        }
        if (alertPollingThread != null) {
            alertPollingThread.interrupt();
            alertPollingThread = null;
        }

        if (syncManager != null) {
            syncManager.unregister();
        }

        try {
            locationExecutor.shutdownNow();
        } catch (Exception ignored) {}
        try {
            rtdbExecutor.shutdownNow();
        } catch (Exception ignored) {}

        if (fusedLocationClient != null && locationCallback != null) {
            try {
                fusedLocationClient.removeLocationUpdates(locationCallback);
            } catch (Exception ignored) {}
            locationCallback = null;
        }

        final String effectiveDriverId = driverId != null ? driverId : truckId;
        final String effectiveTruckId = truckId != null ? truckId : driverId;
        final String stopFlaskToken = flaskToken;
        final String stopIdToken = idToken;

        if ((stopFlaskToken != null && !stopFlaskToken.isEmpty()) && (effectiveDriverId != null || effectiveTruckId != null)) {
            new Thread(() -> {
                try {
                    sendHeartbeatToBackendWithToken(stopFlaskToken, "offline", false,
                            hasLocationPermission() ? "granted" : "denied",
                            null, null, null, null, null);
                    String fbTok = stopIdToken;
                    if (fbTok == null || fbTok.isEmpty()) {
                        ensureIdToken();
                        fbTok = idToken;
                    }
                    if (fbTok != null && !fbTok.isEmpty()) {
                        long nowMs = System.currentTimeMillis();
                        String drvOfflineJson = String.format(Locale.US,
                                "{\"status\": \"offline\", \"currentLat\": null, \"currentLng\": null, \"speed\": 0.0, \"lastUpdated\": %d}",
                                nowMs);
                        String trkOfflineJson = String.format(Locale.US,
                                "{\"status\": \"offline\", \"currentLat\": null, \"currentLng\": null, \"lat\": null, \"lng\": null, \"speed\": 0.0, \"lastUpdated\": %d}",
                                nowMs);
                        if (effectiveDriverId != null) {
                            patchToFirebase("https://wasteroutelive-default-rtdb.firebaseio.com/driver_locations/" + effectiveDriverId + ".json?auth=" + fbTok, drvOfflineJson);
                        }
                        if (effectiveTruckId != null) {
                            patchToFirebase("https://wasteroutelive-default-rtdb.firebaseio.com/trucks/" + effectiveTruckId + ".json?auth=" + fbTok, trkOfflineJson);
                        }
                    }
                } catch (Exception e) {
                    Log.e(TAG, "onDestroy offline status update error", e);
                }
            }).start();
        }
    }

    @Nullable
    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}

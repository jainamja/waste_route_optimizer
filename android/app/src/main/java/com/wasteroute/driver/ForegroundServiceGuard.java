package com.wasteroute.driver;

/**
 * Coordinates safe ForegroundService lifecycle transitions and in-process token caching
 * to prevent ForegroundServiceDidNotStartInTimeException, ForegroundServiceStartNotAllowedException,
 * and Android 14+ SecurityException crashes.
 */
public final class ForegroundServiceGuard {

    public enum StartDirective {
        START_TRACKING,
        UPDATE_TOKEN_ONLY,
        STOP_NO_ACTIVE_FOREGROUND,
        STOP_MISSING_PERMISSION,
        STOP_MISSING_TARGET
    }

    public static final String ACTION_UPDATE_TOKEN = "UPDATE_TOKEN";

    private static volatile String cachedIdToken = null;
    private static volatile String cachedFlaskToken = null;
    private static volatile long cachedTokenExpiresAt = 0L;

    private ForegroundServiceGuard() {}

    public static synchronized void updateCachedTokens(String newIdToken, String newFlaskToken) {
        if (newIdToken != null && !newIdToken.trim().isEmpty()) {
            cachedIdToken = newIdToken;
            cachedTokenExpiresAt = System.currentTimeMillis() + 3300_000L;
        }
        if (newFlaskToken != null && !newFlaskToken.trim().isEmpty()) {
            cachedFlaskToken = newFlaskToken;
        }
    }

    public static synchronized void clearCachedTokens() {
        cachedIdToken = null;
        cachedFlaskToken = null;
        cachedTokenExpiresAt = 0L;
    }

    public static String getCachedIdToken() {
        return cachedIdToken;
    }

    public static String getCachedFlaskToken() {
        return cachedFlaskToken;
    }

    public static long getCachedTokenExpiresAt() {
        return cachedTokenExpiresAt;
    }

    public static boolean isNonEmpty(String value) {
        return value != null && !value.trim().isEmpty();
    }

    /**
     * Evaluates what LocationService.onStartCommand must do without violating
     * Android 8+ startForeground() deadlines or Android 14+ FGS location permission rules.
     */
    public static StartDirective evaluateStartDirective(
            String action,
            boolean hasLocationPermission,
            boolean hasTrackingTarget,
            boolean isForegroundAlreadyActive
    ) {
        if (ACTION_UPDATE_TOKEN.equals(action)) {
            return isForegroundAlreadyActive
                    ? StartDirective.UPDATE_TOKEN_ONLY
                    : StartDirective.STOP_NO_ACTIVE_FOREGROUND;
        }
        if (!hasLocationPermission) {
            return StartDirective.STOP_MISSING_PERMISSION;
        }
        if (!hasTrackingTarget) {
            return StartDirective.STOP_MISSING_TARGET;
        }
        return StartDirective.START_TRACKING;
    }
}

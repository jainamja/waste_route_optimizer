package com.wasteroute.driver;

import org.junit.Before;
import org.junit.Test;

import static org.junit.Assert.*;

public class ForegroundServiceGuardTest {

    @Before
    public void setUp() {
        ForegroundServiceGuard.clearCachedTokens();
    }

    @Test
    public void testUpdateTokenWithoutActiveForegroundServiceMustStop() {
        // Reproduces crash scenario: onIdTokenChanged calls updateToken before LocationService.start()
        ForegroundServiceGuard.StartDirective directive = ForegroundServiceGuard.evaluateStartDirective(
                ForegroundServiceGuard.ACTION_UPDATE_TOKEN,
                false,
                false,
                false
        );
        assertEquals(ForegroundServiceGuard.StartDirective.STOP_NO_ACTIVE_FOREGROUND, directive);
    }

    @Test
    public void testUpdateTokenWhileForegroundActiveUpdatesOnly() {
        ForegroundServiceGuard.StartDirective directive = ForegroundServiceGuard.evaluateStartDirective(
                ForegroundServiceGuard.ACTION_UPDATE_TOKEN,
                true,
                true,
                true
        );
        assertEquals(ForegroundServiceGuard.StartDirective.UPDATE_TOKEN_ONLY, directive);
    }

    @Test
    public void testStartWithoutLocationPermissionRejectedSafely() {
        // Prevents API 34+ SecurityException for FOREGROUND_SERVICE_TYPE_LOCATION
        ForegroundServiceGuard.StartDirective directive = ForegroundServiceGuard.evaluateStartDirective(
                null,
                false,
                true,
                false
        );
        assertEquals(ForegroundServiceGuard.StartDirective.STOP_MISSING_PERMISSION, directive);
    }

    @Test
    public void testStickyRestartWithNullIntentAndNoTargetStopsSafely() {
        ForegroundServiceGuard.StartDirective directive = ForegroundServiceGuard.evaluateStartDirective(
                null,
                true,
                false,
                false
        );
        assertEquals(ForegroundServiceGuard.StartDirective.STOP_MISSING_TARGET, directive);
    }

    @Test
    public void testValidStartTransitionsToTracking() {
        ForegroundServiceGuard.StartDirective directive = ForegroundServiceGuard.evaluateStartDirective(
                null,
                true,
                true,
                false
        );
        assertEquals(ForegroundServiceGuard.StartDirective.START_TRACKING, directive);
    }

    @Test
    public void testInProcessTokenCachePreservesNonEmptyTokens() {
        ForegroundServiceGuard.updateCachedTokens("fb_id_123", "flask_tok_456");
        assertEquals("fb_id_123", ForegroundServiceGuard.getCachedIdToken());
        assertEquals("flask_tok_456", ForegroundServiceGuard.getCachedFlaskToken());
        assertTrue(ForegroundServiceGuard.getCachedTokenExpiresAt() > System.currentTimeMillis());

        // Blank or null updates must not wipe existing valid cached tokens
        ForegroundServiceGuard.updateCachedTokens("", null);
        assertEquals("fb_id_123", ForegroundServiceGuard.getCachedIdToken());
        assertEquals("flask_tok_456", ForegroundServiceGuard.getCachedFlaskToken());

        // Explicit clearCachedTokens (e.g. on BackgroundLocation.stop) wipes both tokens
        ForegroundServiceGuard.clearCachedTokens();
        assertNull(ForegroundServiceGuard.getCachedIdToken());
        assertNull(ForegroundServiceGuard.getCachedFlaskToken());
        assertEquals(0L, ForegroundServiceGuard.getCachedTokenExpiresAt());
    }
}

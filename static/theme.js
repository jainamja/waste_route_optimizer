/**
 * TrashTrekyx — Light Mode Enforcement Engine
 * Forces Light Mode permanently and clears any legacy stored dark preference.
 */
(function () {
    'use strict';
    document.documentElement.setAttribute('data-theme', 'light');
    document.documentElement.style.colorScheme = 'light';
    try {
        localStorage.removeItem('trashtrekyx_theme');
    } catch (e) {}
})();

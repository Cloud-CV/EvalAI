// The parts of a URL that hold a secret: the key in an email verification
// link, and the user ID and token in a password reset link. Anything that
// reports a URL to another service, such as Sentry or Google Analytics,
// filters them out first. Those services filter fields by name, not parts
// of a URL.
(function() {

    'use strict';

    // A URL can also appear encoded inside another one, as in the page
    // address Google Analytics sends, so a slash can be %2F (or %252F).
    var URL_SLASH = '(?:/|%(?:25)?2F)';
    var URL_PART = '(?:(?!%(?:25)?(?:2F|3F|23|26))[^/?#&\\s"\'<>])+';
    var URL_SECRETS = [
        // The app's verification link (account-confirm-email/<key>) and
        // allauth's (accounts/confirm-email/<key>).
        {
            pattern: new RegExp('(' + routePattern('confirm-email/') + ')' + URL_PART, 'gi'),
            replacement: '$1[Filtered]'
        },
        // The app's reset link (password/reset/confirm/<uid>/<token>).
        {
            pattern: new RegExp('(' + routePattern('password/reset/confirm/') + ')' +
                URL_PART + '(' + URL_SLASH + ')' + URL_PART, 'gi'),
            replacement: '$1[Filtered]$2[Filtered]'
        },
        // allauth's reset link (password/reset/key/<uid>-<token>).
        {
            pattern: new RegExp('(' + routePattern('password/reset/key/') + ')' + URL_PART, 'gi'),
            replacement: '$1[Filtered]'
        }
    ];

    angular
        .module('evalai')
        .constant('urlSecrets', {
            filter: filter,
            filterStrings: filterStrings
        });

    // A route's path as a pattern that also matches each character
    // percent-encoded (%61 for "a"): browsers and Django decode them before
    // routing, but the URL a service records keeps them.
    function routePattern(path) {
        return path.split('').map(function(character) {
            if (character === '/') {
                return URL_SLASH;
            }
            return '(?:' + character + '|%(?:25)?' + character.charCodeAt(0).toString(16) + ')';
        }).join('');
    }

    // The text, with each secret replaced by [Filtered].
    function filter(text) {
        return URL_SECRETS.reduce(function(result, secret) {
            return result.replace(secret.pattern, secret.replacement);
        }, text);
    }

    // Filter every string in an object, such as a Sentry event, in place.
    // Returns the object.
    function filterStrings(value, depth) {
        depth = depth || 0;
        if (typeof value === 'string') {
            return filter(value);
        }
        if (value && typeof value === 'object' && depth < 20) {
            Object.keys(value).forEach(function(key) {
                value[key] = filterStrings(value[key], depth + 1);
            });
        }
        return value;
    }

})();

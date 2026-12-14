// Report the frontend's errors to Sentry, with traces of its pages and API
// calls and a replay of the session around each error. The SDK comes from
// Sentry's CDN (see base.html). It stays off where EnvironmentConfig has no
// SENTRY_DSN (config.json), as in local development and the tests.
(function() {

    'use strict';

    // AngularJS passes a promise rejected with anything but an Error to
    // $exceptionHandler as this, followed by the reason as JSON.
    var UNHANDLED_REJECTION = 'Possibly unhandled rejection: ';

    // The parts of a URL that hold a secret: the key in an email
    // verification link, and the user ID and token in a password reset
    // link. Sentry's own scrubbing filters fields by name, not parts of a
    // URL. A URL can also appear encoded inside another one, as in the page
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

    var sentryReporting = {
        setUp: setUp,
        reportingExceptionHandler: reportingExceptionHandler,
        nameSpansByState: nameSpansByState
    };

    // What setUp started, for the run block.
    var reporting = null;

    angular
        .module('evalai')
        .constant('sentryReporting', sentryReporting)
        .config(['$provide', 'EnvironmentConfig', function($provide, EnvironmentConfig) {
            reporting = setUp(window.Sentry, EnvironmentConfig, $provide, window.location);
        }])
        .run(['$rootScope', function($rootScope) {
            nameSpansByState(reporting, $rootScope);
        }]);

    // Start Sentry, and report the errors AngularJS catches itself, which
    // never reach the browser's error handler. Returns null when Sentry is
    // off.
    function setUp(Sentry, config, $provide, location) {
        if (!Sentry || !config.SENTRY_DSN) {
            return null;
        }
        var integrations = [
            // Spans are named after ui-router states (see nameSpansByState),
            // not URLs, which hold challenge and submission IDs.
            Sentry.browserTracingIntegration({
                instrumentPageLoad: false,
                instrumentNavigation: false
            })
        ];
        // A replay records the page's address where no option reaches it.
        // A link with a secret opens from an email, as a new page load, so
        // a page load that starts on one is not recorded.
        if (withoutUrlSecrets(location.href) === location.href) {
            // Masks all text and inputs and blocks media by default.
            integrations.push(Sentry.replayIntegration());
        }
        var client = Sentry.init({
            dsn: config.SENTRY_DSN,
            environment: config.ENVIRONMENT,
            release: config.RELEASE,
            integrations: integrations,
            // The page's address, breadcrumbs and span attributes hold URLs.
            beforeSend: function(event) {
                return scrubUrlSecrets(event, 0);
            },
            beforeSendSpan: function(span) {
                return scrubUrlSecrets(span, 0);
            },
            tracesSampleRate: config.SENTRY_TRACES_SAMPLE_RATE,
            // Only EvalAI's API, so the backend's traces join the page's.
            // Other hosts, such as S3 for submission uploads, would refuse
            // the extra headers.
            tracePropagationTargets: [config.API],
            // A replay only of sessions with an error.
            replaysSessionSampleRate: 0,
            replaysOnErrorSampleRate: 1.0
        });
        if (!client) {
            return null;
        }
        $provide.decorator('$exceptionHandler', ['$delegate', function($delegate) {
            return reportingExceptionHandler(Sentry, $delegate);
        }]);
        return {
            Sentry: Sentry,
            client: client,
            // Started as early as possible, and named once ui-router picks
            // the first state.
            pageLoadSpan: Sentry.startBrowserTracingPageLoadSpan(client, {
                name: withoutUrlSecrets(location.pathname),
                attributes: { 'sentry.segment.name.source': 'url' }
            })
        };
    }

    // A route's path as a pattern that also matches each character
    // percent-encoded (%61 for "a"): browsers and Django decode them before
    // routing, but the URL Sentry records keeps them.
    function routePattern(path) {
        return path.split('').map(function(character) {
            if (character === '/') {
                return URL_SLASH;
            }
            return '(?:' + character + '|%(?:25)?' + character.charCodeAt(0).toString(16) + ')';
        }).join('');
    }

    function withoutUrlSecrets(text) {
        return URL_SECRETS.reduce(function(result, secret) {
            return result.replace(secret.pattern, secret.replacement);
        }, text);
    }

    // Replace the URL secrets in every string of an event or span, in place.
    function scrubUrlSecrets(value, depth) {
        if (typeof value === 'string') {
            return withoutUrlSecrets(value);
        }
        if (value && typeof value === 'object' && depth < 20) {
            Object.keys(value).forEach(function(key) {
                value[key] = scrubUrlSecrets(value[key], depth + 1);
            });
        }
        return value;
    }

    function reportingExceptionHandler(Sentry, $delegate) {
        return function(exception, cause) {
            $delegate(exception, cause);
            if (typeof exception === 'string' && isUnreportedRejection(exception)) {
                return;
            }
            Sentry.captureException(exception, { extra: { cause: cause } });
        };
    }

    // Whether an unhandled rejection is one of two kinds not worth sending:
    // - A failed $http call, which the backend reports itself. JSON leaves
    //   out the response's headers function, so look for its status and
    //   config.
    // - A rejection without a reason, which has nothing to debug by. Each
    //   dialog closed with No or Escape makes one, since the app's
    //   $mdDialog.show(...).then(...) calls do not handle the cancel.
    function isUnreportedRejection(message) {
        if (message.indexOf(UNHANDLED_REJECTION) !== 0) {
            return false;
        }
        var reason = message.slice(UNHANDLED_REJECTION.length);
        if (reason === 'undefined') {
            return true;
        }
        try {
            var value = JSON.parse(reason);
            return Boolean(value) && typeof value.status === 'number' &&
                Boolean(value.config) && typeof value.config === 'object';
        } catch (notJson) {
            return false;
        }
    }

    // Name the page load after the first state ui-router enters, and trace
    // each later state change. A state change counts unless a listener of
    // its start cancels it: route-config cancels some to send them
    // elsewhere, such as a parent state to its first child or a signed-out
    // user to the login page.
    function nameSpansByState(started, $rootScope) {
        if (!started) {
            return;
        }
        var Sentry = started.Sentry;
        var source = { 'sentry.segment.name.source': 'route' };
        var firstState = true;
        $rootScope.$on('$stateChangeStart', function(event, toState) {
            // Decided once every listener has seen the start, so a
            // cancellation is known, but before the state change asks for
            // its templates and data: $http sends a request from this same
            // queue, later, so the requests join the state change's trace.
            $rootScope.$evalAsync(function() {
                if (event.defaultPrevented) {
                    return;
                }
                if (firstState) {
                    firstState = false;
                    if (started.pageLoadSpan) {
                        started.pageLoadSpan.updateName(toState.name);
                        started.pageLoadSpan.setAttributes(source);
                    }
                    // Errors are tagged with the scope's name, which the
                    // page load set to the URL.
                    Sentry.getCurrentScope().setTransactionName(toState.name);
                    return;
                }
                // A new span ends the one before.
                Sentry.startBrowserTracingNavigationSpan(started.client, {
                    op: 'navigation',
                    name: toState.name,
                    attributes: source
                });
            });
        });
    }

})();

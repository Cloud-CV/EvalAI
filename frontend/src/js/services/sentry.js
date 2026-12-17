// Report the frontend's errors to Sentry, with traces of its pages and API
// calls and a replay of the session around each error. The SDK comes from
// Sentry's CDN (see base.html). It stays off where EnvironmentConfig has no
// SENTRY_DSN (config.json), as in local development and the tests.
(function() {

    'use strict';

    // AngularJS passes a promise rejected with anything but an Error to
    // $exceptionHandler as this, followed by the reason as JSON.
    var UNHANDLED_REJECTION = 'Possibly unhandled rejection: ';

    // What ui-router rejects a state change with when it is replaced by a
    // newer one, or cancelled on purpose, as route-config does to send it
    // elsewhere. Neither is an error. 'transition failed' still is.
    var ROUTINE_TRANSITION_ENDS = [
        'transition superseded',
        'transition prevented',
        'transition aborted'
    ];

    // A template that got no response (HTTP status -1): the request was cut
    // off, as when the page is left or closed, or the browser is offline.
    // The minified AngularJS gives the status as the p1 parameter of an
    // error URL, the full one in words.
    var TEMPLATE_WITHOUT_RESPONSE = /^\[\$templateRequest:tpload\][\s\S]*(?:[?&]p1=-1(?:&|$)|HTTP status: -1\b)/;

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
        .config(['$provide', 'EnvironmentConfig', 'urlSecrets', function($provide, EnvironmentConfig, urlSecrets) {
            reporting = setUp(window.Sentry, EnvironmentConfig, $provide, window.location, urlSecrets);
        }])
        .run(['$rootScope', function($rootScope) {
            nameSpansByState(reporting, $rootScope);
        }]);

    // Start Sentry, and report the errors AngularJS catches itself, which
    // never reach the browser's error handler. Returns null when Sentry is
    // off. urlSecrets filters the secrets some URLs hold, such as the token
    // in a password reset link.
    function setUp(Sentry, config, $provide, location, urlSecrets) {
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
        if (urlSecrets.filter(location.href) === location.href) {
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
                return urlSecrets.filterStrings(event);
            },
            beforeSendSpan: function(span) {
                return urlSecrets.filterStrings(span);
            },
            tracesSampleRate: config.SENTRY_TRACES_SAMPLE_RATE,
            // Only EvalAI's API, so the backend's traces join the page's.
            // Other hosts, such as S3 for submission uploads, would refuse
            // the extra headers.
            tracePropagationTargets: [config.API],
            // Not EvalAI's errors:
            // - GitHub's star button script, loaded by the footers, throws
            //   when the page it changes has moved on.
            // - Code that a desktop app runs in the page, such as an Electron
            //   wrapper's, can fail to parse. EvalAI's own scripts are files
            //   that parse (ESLint checks them).
            denyUrls: [/^https?:\/\/buttons\.github\.io\//],
            ignoreErrors: ['SyntaxError: Illegal return statement'],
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
                name: urlSecrets.filter(location.pathname),
                attributes: { 'sentry.segment.name.source': 'url' }
            })
        };
    }

    function reportingExceptionHandler(Sentry, $delegate) {
        return function(exception, cause) {
            $delegate(exception, cause);
            if (isUnreported(exception, cause)) {
                return;
            }
            Sentry.captureException(exception, { extra: { cause: cause } });
        };
    }

    // Whether an error AngularJS caught is routine, not worth sending.
    function isUnreported(exception, cause) {
        if (typeof exception === 'string') {
            return isUnreportedRejection(exception);
        }
        if (!(exception instanceof Error)) {
            return false;
        }
        // AngularJS passes a rejection with an Error as the Error, and says
        // so in the cause.
        if (typeof cause === 'string' && cause.indexOf(UNHANDLED_REJECTION) === 0 &&
                ROUTINE_TRANSITION_ENDS.indexOf(exception.message) !== -1) {
            return true;
        }
        return TEMPLATE_WITHOUT_RESPONSE.test(exception.message);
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

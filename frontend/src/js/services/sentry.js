// Report the frontend's errors to Sentry, with traces of its pages and API
// calls and a replay of the session around each error. The SDK comes from
// Sentry's CDN (see base.html). It stays off where EnvironmentConfig has no
// SENTRY_DSN (config.json), as in local development and the tests.
(function() {

    'use strict';

    // AngularJS passes a promise rejected with anything but an Error, such as
    // an $http response, to $exceptionHandler as a string that starts with
    // this. The backend reports its own failures, so these are not sent.
    var UNHANDLED_REJECTION = 'Possibly unhandled rejection';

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
            reporting = setUp(window.Sentry, EnvironmentConfig, $provide);
        }])
        .run(['$rootScope', function($rootScope) {
            nameSpansByState(reporting, $rootScope);
        }]);

    // Start Sentry, and report the errors AngularJS catches itself, which
    // never reach the browser's error handler. Returns null when Sentry is
    // off.
    function setUp(Sentry, config, $provide) {
        if (!Sentry || !config.SENTRY_DSN) {
            return null;
        }
        var client = Sentry.init({
            dsn: config.SENTRY_DSN,
            environment: config.ENVIRONMENT,
            release: config.RELEASE,
            integrations: [
                // Spans are named after ui-router states (see
                // nameSpansByState), not URLs, which hold challenge and
                // submission IDs.
                Sentry.browserTracingIntegration({
                    instrumentPageLoad: false,
                    instrumentNavigation: false
                }),
                // Masks all text and inputs and blocks media by default.
                Sentry.replayIntegration()
            ],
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
                name: window.location.pathname,
                attributes: { 'sentry.segment.name.source': 'url' }
            })
        };
    }

    function reportingExceptionHandler(Sentry, $delegate) {
        return function(exception, cause) {
            $delegate(exception, cause);
            if (typeof exception === 'string' && exception.indexOf(UNHANDLED_REJECTION) === 0) {
                return;
            }
            Sentry.captureException(exception, { extra: { cause: cause } });
        };
    }

    // Name the page load after the first state, then start a navigation span
    // for each state change after it. A new span ends the one before.
    function nameSpansByState(started, $rootScope) {
        if (!started) {
            return;
        }
        var firstState = true;
        $rootScope.$on('$stateChangeStart', function(event, toState) {
            var source = { 'sentry.segment.name.source': 'route' };
            if (firstState) {
                firstState = false;
                if (started.pageLoadSpan) {
                    started.pageLoadSpan.updateName(toState.name);
                    started.pageLoadSpan.setAttributes(source);
                }
                // Errors are tagged with the scope's name, which the page
                // load set to the URL.
                started.Sentry.getCurrentScope().setTransactionName(toState.name);
                return;
            }
            started.Sentry.startBrowserTracingNavigationSpan(started.client, {
                op: 'navigation',
                name: toState.name,
                attributes: source
            });
        });
    }

})();

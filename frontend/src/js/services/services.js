// define services here

// Basic utilities
(function() {

    'use strict';

    angular
        .module('evalai')
        .service('utilities', utilities);

    utilities.$inject = ['$http', 'EnvironmentConfig'];

    // What a request that got no response tells its error handler.
    var NO_RESPONSE_ERROR = 'Could not reach EvalAI. Please check your connection and try again.';

    function utilities($http, EnvironmentConfig) {

        // factory for API calls
        this.sendRequest = function(parameters, header, type) {
            var url = EnvironmentConfig.API + parameters.url;
            var data = parameters.data;
            var token = parameters.token;
            var method = parameters.method;
            var successCallback = parameters.callback.onSuccess;
            var errorCallback = parameters.callback.onError;

            // check for authenticated calls
            if (parameters.token != null) {
                var headers = {
                    'Authorization': "Token " + token
                };
            }

            // function to check for applying header
            function pick(arg, def) {
                return (typeof arg == 'undefined' ? def : arg);
            }

            header = pick(header, 'header');
            var req = {
                method: method,
                url: url,
            };
            if (header == 'header') {
                req.headers = headers;
            }
            if (method == "POST" || method == "PUT" || method == "PATCH") {
                req.data = data;
            }

            // for file upload
            if (method == "POST" || method == "PATCH" || method == "PUT") {
                if (type == "upload") {
                    // alert("")
                    headers = {
                        'Content-Type': undefined,
                        'Authorization': "Token " + token
                    };
                    req.transformRequest = function(data) {
                        return data;
                    };

                    req.headers = headers;
                }
            }

            $http(req)
                .then(successCallback, errorCallback && function(response) {
                    // A request that got no response (status -1), such as
                    // one sent offline or cut off, has no data. Handlers
                    // read the API's errors from it, as in
                    // response.data.error, so it gets one in that shape.
                    if (response.status <= 0 && response.data == null) {
                        response.data = { error: NO_RESPONSE_ERROR };
                    }
                    return errorCallback(response);
                });
        };

        this.storeData = function(key, value) {
            localStorage.setItem(key, JSON.stringify(value));
        };

        this.getData = function(key) {
            if (localStorage.getItem(key) === null) {
                return false;
            } else {
                return JSON.parse(localStorage.getItem(key));
            }
        };

        this.deleteData = function(key) {
            localStorage.removeItem(key);
        };

        // user verification auth service
        this.isAuthenticated = function() {
            if (this.getData('userKey')) {
                return true;
            } else {
                return false;
            }
        };

        this.resetStorage = function() {
            localStorage.clear();
        };

        this.showLoader = function() {
            angular.element("#sim-loader").show();
            angular.element(".web-container").addClass('low-screen');
        };

        this.hideLoader = function() {
            angular.element("#sim-loader").fadeOut();
            angular.element(".web-container").removeClass('low-screen');
        };

        this.showButton = function() {
            angular.element("#scroll-up").show();
        };

        this.hideButton = function() {
            angular.element("#scroll-up").fadeOut();
        };

        this.passwordStrength = function(password){

           //Regular Expressions.  
            var regex = new Array();
            regex.push("[A-Z]","[a-z]","[0-9]","[$$!%*#?&]");

            var passed = 0;
            //Validate for each Regular Expression.  
            for (var i = 0; i < regex.length; i++) {
                if (new RegExp(regex[i]).test(password)) {
                    passed++;
                }
            }
            //Validate for length of Password.  
            if (passed > 2 && password.length > 8) {
                passed++;
            }
 
            var color = "";
            var strength = "";
            if (passed == 1) {
                strength = "Weak";
                color = "red";
            } else if (passed == 2) {
                strength = "Average";
                color = "darkorange";
            } else if (passed == 3) {
                strength = "Good";
                color = "green";
            } else if (passed == 4) {
                strength = "Strong";
                color = "darkgreen";
            } else if (passed == 5) {
                strength = "Very Strong";
                color = "darkgreen";
            }
            return [strength, color];
       };

        this.getEnvironment = function() {
            switch (EnvironmentConfig.API) {
                case "http://localhost:8000/api/": return "local";
                case "https://staging.eval.ai/api/": return "staging";
                case "https://eval.ai/api/": return "production";
                default: return "other";
            }
        };

        this.isEmailVerificationError = function(errorData) {
            if (!errorData || !errorData.detail) {
                return false;
            }
            var detail = errorData.detail.toString().toLowerCase();
            return detail.indexOf("verify") !== -1 && detail.indexOf("email") !== -1;
        };

        this.handlePermissionDeniedError = function($state, response) {
            if (!response || response.status !== 403) {
                return false;
            }

            var errorData = response.data || {};
            var isEmailVerification = this.isEmailVerificationError(errorData);
            var message = errorData.error || errorData.detail;

            if (isEmailVerification) {
                this.storeData("emailError", errorData.detail);
                this.deleteData("permissionDeniedMessage");
            } else {
                this.deleteData("emailError");
                this.storeData(
                    "permissionDeniedMessage",
                    message || "Sorry, you do not have permission to view this page."
                );
            }

            $state.go("web.permission-denied");
            return true;
        };

        var IANA_TIMEZONE_ALIASES = {
            'Europe/Kyiv': 'Europe/Kiev',
            'America/Ciudad_Juarez': 'America/Ojinaga',
            'America/Nuuk': 'America/Godthab',
            'Asia/Qostanay': 'Asia/Almaty',
            'Asia/Yangon': 'Asia/Rangoon',
            'Pacific/Kanton': 'Pacific/Enderbury'
        };

        function parseTimestamp(dateValue) {
            var timestamp = (dateValue !== null && dateValue !== undefined && dateValue !== '')
                ? new Date(dateValue).getTime()
                : NaN;
            if (isNaN(timestamp)) {
                timestamp = Date.now();
            }
            return timestamp;
        }

        this.getGmtOffset = function(dateValue) {
            var timestamp = parseTimestamp(dateValue);
            var offset = moment(timestamp).utcOffset();
            var sign = offset >= 0 ? '+' : '-';
            var absOffset = Math.abs(offset);
            var hours = Math.floor(absOffset / 60);
            var minutes = absOffset % 60;
            return 'GMT ' + sign + ' ' + hours + ':' + (minutes < 10 ? '0' : '') + minutes;
        };

        this.getTimezoneAbbr = function(dateValue) {
            var timestamp = parseTimestamp(dateValue);

            var ianaTz = null;
            try {
                if (typeof Intl !== 'undefined' && Intl.DateTimeFormat) {
                    ianaTz = Intl.DateTimeFormat().resolvedOptions().timeZone;
                }
            } catch (e) {
                ianaTz = null;
            }

            if (ianaTz) {
                var zone = moment.tz.zone(ianaTz);
                if (!zone && IANA_TIMEZONE_ALIASES[ianaTz]) {
                    zone = moment.tz.zone(IANA_TIMEZONE_ALIASES[ianaTz]);
                }
                if (zone) {
                    return zone.abbr(timestamp);
                }

                // Avoid falling back to moment.tz.guess(), which uses offset-only
                // heuristics when Intl's IANA zone is missing from moment-timezone
                // data (e.g. mapping UTC+3 to Europe/Moscow / MSK).
                try {
                    var formatter = new Intl.DateTimeFormat('en-US', {
                        timeZone: ianaTz,
                        timeZoneName: 'short'
                    });
                    if (formatter.formatToParts) {
                        var parts = formatter.formatToParts(new Date(timestamp));
                        for (var i = 0; i < parts.length; i++) {
                            if (parts[i].type === 'timeZoneName' && parts[i].value) {
                                return parts[i].value;
                            }
                        }
                    }
                } catch (e) {
                    // Fall through to moment.tz.guess() below.
                }
            }

            var guessedTz = moment.tz.guess();
            var guessedZone = guessedTz ? moment.tz.zone(guessedTz) : null;
            return guessedZone ? guessedZone.abbr(timestamp) : '';
        };
    }

})();

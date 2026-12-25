// Invoking IIFE
(function () {

    'use strict';

    angular
        .module('evalai')
        .controller('SubmissionFilesCtrl', SubmissionFilesCtrl);

    SubmissionFilesCtrl.$inject = ['utilities', '$rootScope', '$state', '$stateParams', '$timeout'];

    function SubmissionFilesCtrl(utilities, $rootScope, $state, $stateParams, $timeout) {

        var vm = this;
        var requestedFile = angular.copy($stateParams);
        vm.bucket = $stateParams.bucket;
        vm.key = $stateParams.key;
        var userKey = utilities.getData('userKey');
        var parameters = {};
        parameters.url = 'jobs/submission_files/?';
        if ($stateParams.submission && $stateParams.field) {
            parameters.url += 'submission=' + encodeURIComponent($stateParams.submission) +
                '&field=' + encodeURIComponent($stateParams.field);
        } else {
            parameters.url += 'bucket=' + encodeURIComponent(vm.bucket) + '&key=' + encodeURIComponent(vm.key) +
                '&delivery=filtered';
        }
        parameters.method = 'GET';
        parameters.token = userKey;
        parameters.callback = {
            onSuccess: function (response) {
                if (response.status === 200 && typeof response.data.log === 'string') {
                    var blob = new Blob([response.data.log], {type: 'text/plain;charset=utf-8'});
                    var url = window.URL.createObjectURL(blob);
                    var anchor = document.createElement('a');
                    anchor.href = url;
                    anchor.download = response.data.filename;
                    document.body.appendChild(anchor);
                    anchor.click();
                    document.body.removeChild(anchor);
                    $timeout(function () {
                        window.URL.revokeObjectURL(url);
                    }, 1000);
                } else if (response.status === 200 && response.data.signed_url) {
                    window.location.href = response.data.signed_url;
                } else {
                    $state.go('error-404');
                }
            },
            onError: function (response) {
                if (response.status === 401) {
                    // The auth interceptor is already routing to login.
                    $rootScope.previousState = 'get-submission-related-files';
                    $rootScope.previousStateParams = requestedFile;
                    return;
                }
                if (response.status === 410) {
                    // The file was deleted from storage.
                    vm.unavailable = response.data.error;
                    return;
                }
                vm.data = response.data;
                $state.go('error-404');
                $rootScope.notify('error', vm.data.error);
            }
        };
        utilities.sendRequest(parameters);
    }
})();

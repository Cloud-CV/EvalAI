'use strict';

describe('Unit tests for submission files controller', function () {
    beforeEach(angular.mock.module('evalai'));

    var $controller, createController, $rootScope, $scope, utilities, $state, $stateParams, vm;

    beforeEach(inject(function (_$controller_, _$rootScope_, _utilities_, _$state_, _$stateParams_) {
        $controller = _$controller_;
        $rootScope = _$rootScope_;
        utilities = _utilities_;
        $state =_$state_;
        $stateParams = _$stateParams_;

        $scope = $rootScope.$new();
        createController = function () {
            return $controller('SubmissionFilesCtrl', {$scope: $scope});
        };
    }));

    describe('Global variables', function () {
        it('requests a fresh download for an exported submission field', function () {
            $stateParams.submission = '15';
            $stateParams.field = 'stdout_file';
            spyOn(utilities, 'sendRequest');
            createController();
            expect(utilities.sendRequest.calls.mostRecent().args[0].url).toBe(
                'jobs/submission_files/?submission=15&field=stdout_file'
            );
        });

        it('encodes the complete storage key for older links', function () {
            $stateParams.bucket = 'test-bucket';
            $stateParams.key = 'media/example & file.txt';
            spyOn(utilities, 'sendRequest');
            createController();
            expect(utilities.sendRequest.calls.mostRecent().args[0].url).toBe(
                'jobs/submission_files/?bucket=test-bucket&key=media%2Fexample%20%26%20file.txt&delivery=filtered'
            );
        });

        it('has default values', function () {
            utilities.storeData('userKey', 'encrypted key');
            spyOn(utilities, 'getData');
            vm = createController();
            expect(utilities.getData).toHaveBeenCalledWith('userKey');
            expect(vm.bucket).toEqual($stateParams.bucket);
            expect(vm.key).toEqual($stateParams.key);
        });
    });

    describe('Unit tests for backend calls on load of controller', function () {
        var success, status;
        var errorResponse = {
            error: 'error'
        };
        var successResponse = {
            signed_url: "http://example.com"
        };

        beforeEach(function () {
            spyOn($rootScope, 'notify');
            spyOn($state, 'go');

            utilities.sendRequest = function (parameters) {
                if (success) {
                    parameters.callback.onSuccess({
                        data: successResponse,
                        status: status
                    });
                } else {
                    parameters.callback.onError({
                        data: errorResponse,
                        status: status
                    });
                }
            };
        });

        it('saves filtered log text locally and releases the blob', function () {
            var defer = jasmine.createSpy('defer');
            var anchor = document.createElement('a');
            spyOn(anchor, 'click');
            spyOn(document, 'createElement').and.returnValue(anchor);
            spyOn(window.URL, 'createObjectURL').and.returnValue('blob:fixture');
            spyOn(window.URL, 'revokeObjectURL');
            spyOn(utilities, 'getData').and.returnValue('test-session');
            utilities.sendRequest = function (parameters) {
                expect(parameters.token).toBe('test-session');
                parameters.callback.onSuccess({
                    status: 200,
                    data: {log: 'Output', filename: 'diagnostic.txt'}
                });
            };
            $controller('SubmissionFilesCtrl', {$scope: $scope, $timeout: defer});
            expect(anchor.click).toHaveBeenCalled();
            expect(anchor.download).toBe('diagnostic.txt');
            defer.calls.mostRecent().args[0]();
            expect(window.URL.revokeObjectURL).toHaveBeenCalledWith('blob:fixture');
        });

        it('404 error on file submission `jobs/submission_files/?bucket=<bucket>&key=<key>`', function () {
            success = true;
            status = 404;
            vm = createController();
            expect($state.go).toHaveBeenCalledWith('error-404');
        });

        it('leaves login to the interceptor and resumes the original download after a 401', function () {
            success = false;
            status = 401;
            $stateParams.submission = '15';
            $stateParams.field = 'stdout_file';
            createController();
            delete $stateParams.submission;
            expect($rootScope.previousState).toBe('get-submission-related-files');
            expect($rootScope.previousStateParams.submission).toBe('15');
            expect($rootScope.previousStateParams.field).toBe('stdout_file');
            expect($state.go).not.toHaveBeenCalled();
            expect($rootScope.notify).not.toHaveBeenCalled();
        });

        it('stays on the page and explains when the file was deleted', function () {
            success = false;
            status = 410;
            vm = createController();
            expect(vm.unavailable).toBe(errorResponse.error);
            expect($state.go).not.toHaveBeenCalled();
            expect($rootScope.notify).not.toHaveBeenCalled();
        });

        it('backend error `jobs/submission_files/?bucket=<bucket>&key=<key>`', function () {
            success = false;
            status = 404;
            vm = createController();
            expect($state.go).toHaveBeenCalledWith('error-404');
            expect(vm.data).toEqual(errorResponse);
            expect($rootScope.notify).toHaveBeenCalledWith('error', errorResponse.error);
        });
    });
});

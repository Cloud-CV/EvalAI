'use strict';

describe('Unit tests for the mathjax-bind directive', function () {
    beforeEach(angular.mock.module('evalai', function ($urlRouterProvider) {
        $urlRouterProvider.deferIntercept();
    }));

    var $compile, $rootScope, $timeout, savedMathJax;

    beforeEach(inject(function (_$compile_, _$rootScope_, _$timeout_) {
        $compile = _$compile_;
        $rootScope = _$rootScope_;
        $timeout = _$timeout_;
        savedMathJax = window.MathJax;
    }));

    afterEach(function () {
        window.MathJax = savedMathJax;
    });

    function render(text) {
        var scope = $rootScope.$new();
        scope.description = text;
        var element = $compile('<div mathjax-bind="description"></div>')(scope);
        scope.$digest();
        $timeout.flush();
        return element;
    }

    it('typesets the text with MathJax', function () {
        window.MathJax = { Hub: jasmine.createSpyObj('Hub', ['Queue']) };

        var element = render('Score: $$x^2$$');

        expect(element.html()).toBe('Score: $$x^2$$');
        expect(window.MathJax.Hub.Queue).toHaveBeenCalledWith(['Typeset', window.MathJax.Hub, element[0]]);
    });

    it('shows the text as written when MathJax did not load', function () {
        delete window.MathJax;

        var element;
        expect(function () { element = render('Score: $$x^2$$'); }).not.toThrow();
        expect(element.html()).toBe('Score: $$x^2$$');
    });
});

var gulp = require('gulp'),
    del = require('del'),
    _ = require('lodash'),
    fs = require('fs'),
    path = require('path'),
    concat = require('gulp-concat'),
    sass = require('gulp-sass')(require('sass')),
    postcss = require('gulp-postcss'),
    cleanCSS = require('gulp-clean-css'),
    sourcemaps = require('gulp-sourcemaps'),
    autoprefixer = require('autoprefixer'),
    merge = require('merge-stream'),
    rename = require('gulp-rename'),
    inject = require('gulp-inject'),
    uglify = require('gulp-uglify'),
    eslint = require('gulp-eslint'),
    cachebust = require('gulp-cache-bust'),
    connectModRewrite = require('connect-modrewrite'),
    connect = require('gulp-connect'),
    through = require('through2'),
    gulp_if = require('gulp-if'),
    replace = require('gulp-replace');

// development task
var production = false;
var scripts = JSON.parse(fs.readFileSync('frontend/app.scripts.json'));
var styles = JSON.parse(fs.readFileSync('frontend/app.styles.json'));
var configJson = JSON.parse(fs.readFileSync('frontend/src/js/config.json'));

function clean() {
    return del(['frontend/dist/*']);
};

/*
Concat all js libs
*/
function vendorjs() {
    var paths = [];
    _.forIn(scripts.chunks, function(chunkScripts, chunkName) {
        chunkScripts.forEach(function(script) {
            var scriptFileName = scripts.paths[script];

            if (!fs.existsSync(__dirname + '/' + scriptFileName)) {

                throw console.error('Required path doesn\'t exist: ' + __dirname + '/' + scriptFileName, script)
            }
            paths.push(scriptFileName);
        });
    });
    return gulp.src(paths)
        .pipe(concat('vendor.js'))
        .pipe(gulp.dest("frontend/dist/vendors"))
}

/*
Concat all css libs
*/
function vendorcss() {
    var paths = [];
    _.forIn(styles.chunks, function(chunkStyles, chunkName) {
        chunkStyles.forEach(function(style) {
            var styleFileName = styles.paths[style];

            if (!fs.existsSync(__dirname + '/' + styleFileName)) {

                throw console.error('Required path doesn\'t exist: ' + __dirname + '/' + styleFileName, style)
            }
            paths.push(styleFileName);
        });
    });
    return gulp.src(paths)
        .pipe(concat('vendor.css'))
        .pipe(gulp.dest("frontend/dist/vendors"))
}

/*
minify and compress custom css files
*/
function css() {
    return gulp.src('frontend/src/css/main.scss')
        .pipe(sass({ silenceDeprecations: ['legacy-js-api', 'import'] }).on('error', sass.logError))
        .pipe(sourcemaps.init())
        .pipe(postcss([autoprefixer()]))
        .pipe(gulp_if(production, cleanCSS()))
        .pipe(gulp_if(production, rename({ suffix: '.min' })))
        .pipe(sourcemaps.write())
        .pipe(gulp.dest('frontend/dist/css'))
        .pipe(connect.reload());
}

/*
Templates are fetched with ?t=<build time> (see preventTemplateCache in
app.js), so a new deploy is never served templates the browser cached. It is
filled in before the source maps start, so the maps match the files served.
*/
var buildTimestamp = String(Date.now());

/*
Concat one folder of angular scripts into dist/js. Production minifies it and
writes its source map beside it, which Sentry fetches to show the original
files and lines in a stack trace.
*/
function bundleScripts(sources, name) {
    return gulp.src(sources)
        .pipe(replace('___REPLACE_IN_GULP___', buildTimestamp))
        .pipe(gulp_if(production, sourcemaps.init()))
        .pipe(concat(name))
        .pipe(gulp_if(production, rename({ suffix: '.min' })))
        .pipe(gulp_if(production, uglify({ mangle: false })))
        .pipe(gulp_if(production, sourcemaps.write('.')))
        .pipe(gulp.dest('frontend/dist/js'));
}

/*
minify angular scripts
*/
function js() {
    return merge(
        bundleScripts('frontend/src/js/app.js', 'app.js'),
        bundleScripts('frontend/src/js/route-config/*.js', 'route-config.js'),
        bundleScripts('frontend/src/js/controllers/*.js', 'controllers.js'),
        bundleScripts('frontend/src/js/directives/*.js', 'directives.js'),
        bundleScripts('frontend/src/js/filters/*.js', 'filters.js'),
        bundleScripts('frontend/src/js/services/*.js', 'services.js')
    ).pipe(connect.reload());
}

/*
minify and compress html files
*/
function html() {
    return gulp.src('frontend/src/views/web/**/*.html')
        // .pipe(gulp_if(production, htmlmin({ collapseWhitespace: true })))
        .pipe(gulp.dest('frontend/dist/views/web/'))
        .pipe(connect.reload());
}


/*
for image compression
*/
function images() {
    return gulp.src('frontend/src/images/**/*')
        // .pipe(gulp_if(production, imagemin()))
        .pipe(gulp.dest('frontend/dist/images'));
}

/*
Fonts
*/
function fonts() {
    var font = gulp.src([
            'bower_components/font-awesome/fonts/fontawesome-webfont.*',
            'bower_components/materialize/fonts/**/*',
            'frontend/src/fonts/*'
        ])
        .pipe(gulp.dest('frontend/dist/fonts/'));

    var fontCss = gulp.src([
            'bower_components/font-awesome/css/font-awesome.css'
        ])
        .pipe(gulp_if(production, cleanCSS()))
        .pipe(gulp_if(production, rename({ suffix: '.min' })))
        .pipe(sourcemaps.write())
        .pipe(gulp.dest('frontend/dist/css/'));

    return merge(font, fontCss);
}

/*
Write the environment's settings from config.json to dist/js/config.js, as the
EnvironmentConfig constant of the evalai-config module. A Docker build passes
the commit it builds as EVALAI_GIT_REVISION (see docker/prod/nodejs/Dockerfile),
which names the release of the frontend's Sentry events.
*/
function writeConfig(environmentName) {
    var environment = configJson[environmentName];
    var constantName = Object.keys(environment)[0];
    var environmentConfig = _.assign({}, environment[constantName]);
    var revision = process.env.EVALAI_GIT_REVISION;
    if (revision && revision !== 'unknown') {
        environmentConfig.RELEASE = revision;
    }
    return gulp.src('frontend/src/js/config.sample.js')
        .pipe(replace('moduleName', 'evalai-config'))
        .pipe(replace('constantName', constantName))
        .pipe(replace('{"configKey": "configValue"}', JSON.stringify(environmentConfig)))
        .pipe(rename({
            basename: 'config'
        }))
        .pipe(gulp_if(production, rename({ suffix: '.min' })))
        .pipe(gulp.dest('frontend/dist/js'));
}

function configProd() {
    return writeConfig('production');
}

function configStaging() {
    return writeConfig('staging');
}

function configDev() {
    return writeConfig('local');
}

/*
Inject path of css and js files in index.html 
*/
function injectpaths() {
    var target = gulp.src('frontend/base.html');
    var sources = gulp.src([
        'frontend/dist/vendors/*.js',
        'frontend/dist/js/*.js',
        'frontend/dist/vendors/*.css',
        'frontend/dist/css/*.css',
    ], { read: false });
    return target
        .pipe(inject(sources, { ignorePath: 'frontend', addRootSlash: true }))
        .pipe(gulp_if('*.js', production ? uglify() : through.obj()))
        .pipe(gulp_if('*.css', production ? cleanCSS() : through.obj()))
        .pipe(production ? cachebust({ type: 'timestamp' }) : through.obj())
        .pipe(rename({
            basename: "index"
        }))
        .pipe(gulp.dest('frontend/'));
}

/*
js linting
*/
var lint_path = {
    js: ['frontend/src/js/**/*.js', ]
}

function lint() {
    return gulp.src(lint_path.js)
        .pipe(eslint({}))
        .pipe(eslint.format())
        .pipe(eslint.results(function(results) {
            // Get the count of lint errors 
            var countError = results.errorCount;
            //Get the count of lint warnings
            var countWarning = results.warningCount;
            if (countError === 0) {
                if (countWarning > 0) {
                    console.warn("Please remove lint warnings in production env.");
                }
            } else {
                connect.serverClose();
                console.error("Please remove lint errors to connect the server");
            }
        }))
        .pipe(eslint.failAfterError())
}

/* 
Start a server for serving frontend
*/
function startServer() {
    // initially close the existance server if exists
    connect.serverClose();
    connect.server({
        root: 'frontend/',
        port: 8888,
        host: '0.0.0.0',
        livereload: true,
        middleware: function(connect) {
            return [
                connectModRewrite([
                    '!\\.html|\\.js|\\.css|\\.ico|\\.png|\\.gif|\\.jpg|\\.woff|.\\.ttf|.\\otf|\\.jpeg|\\.swf.*$ /index.html [NC,L]'
                ])
            ];
        }
    });
}

function watch() {
    gulp.watch('frontend/src/js/**/*.js', js);
    gulp.watch('frontend/src/css/**/*.scss', css);
    gulp.watch('frontend/src/views/web/**/*.html', html);
    gulp.watch('frontend/src/images/**/*', images);
    gulp.watch('bower_components/materialize/fonts/**/*', fonts);
    gulp.watch('bower_components/materialize/fonts/**/*', fonts);
}



var parallelTasks = gulp.parallel(vendorcss, vendorjs, css, js, html, images, fonts);

gulp.task('production', gulp.series(clean, function(done) {
    production = true;
    done();
}, parallelTasks, configProd, injectpaths, lint));

gulp.task('staging', gulp.series(clean, function(done) {
    production = true;
    done();
}, parallelTasks, configStaging, injectpaths, lint));

gulp.task('dev', gulp.series(clean, function(done) {
    production = false;
    done();
}, parallelTasks, configDev, injectpaths, lint));

gulp.task('dev:runserver', gulp.series(clean ,function(done) {
    production = false;
    done();
}, parallelTasks, configDev, injectpaths, lint, gulp.parallel(watch, startServer)));

gulp.task('runserver', gulp.series(function(done) {
    production = false;
    done();
}, gulp.parallel(watch, startServer)));

project('hello-win', 'c', version: '0.1.0')

cc = meson.get_compiler('c')

if cc.get_define('__MINGW32__') != ''
  msvc_cross_dep = dependency('', required: false)
else
  msvc_cross_dep = dependency('msvc-cross')
endif

executable('hello', 'main.c', dependencies: msvc_cross_dep)

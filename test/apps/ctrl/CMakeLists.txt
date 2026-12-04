set(EXCLUDE_LIST " ")
set(PREFIX "apps-")
file(GLOB PY_TEST_FILES ctrl-*.py)
get_test_files(PY_TEST_FILES "${EXCLUDE_LIST}" PY_TEST_NAMES)

add_python_test(PY_TEST_NAMES ${PREFIX} 0 "ctrl-args.py")
add_python_test(PY_TEST_NAMES ${PREFIX} 2 "ctrl-broker.py")
add_python_test(PY_TEST_NAMES ${PREFIX} 2 "ctrl-dynsec.py")

check_for_missing_tests(PY_TEST_NAMES)


function(add_ctrl_shell_test TEST_NAME)
	if(NOT WITH_CTRL_SHELL OR NOT EDITLINE_FOUND)
		return()
	endif()
	add_executable(${TEST_NAME}
		${TEST_NAME}.cpp
		${mosquitto_SOURCE_DIR}/common/json_help.c
		$<TARGET_OBJECTS:ctrl_shell>
		$<TARGET_OBJECTS:ctrl_shell_mock>
		$<TARGET_OBJECTS:libmosquitto_mock>
	)
	target_compile_definitions(${TEST_NAME} PRIVATE
		WITH_CTRL_SHELL
		WITH_EDITLINE
	)
	target_include_directories(${TEST_NAME} PRIVATE
		${mosquitto_SOURCE_DIR}
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl
		${mosquitto_SOURCE_DIR}/common
		${mosquitto_SOURCE_DIR}/include
		${mosquitto_SOURCE_DIR}/lib
		${mosquitto_SOURCE_DIR}/test/mock
		${mosquitto_SOURCE_DIR}/test/mock/apps/mosquitto_ctrl
		${mosquitto_SOURCE_DIR}/test/mock/lib
	)
	target_link_libraries(${TEST_NAME} PRIVATE
		GTest::gmock_main
		editline_mock
		pthread_mock
		cjson
		libmosquitto_common
	)
	gtest_discover_tests(${TEST_NAME})
endfunction()

function(add_ctrl_shell_test_real_editline TEST_NAME)
	if(NOT WITH_CTRL_SHELL OR NOT EDITLINE_FOUND)
		return()
	endif()
	add_executable(${TEST_NAME}
		${TEST_NAME}.cpp
		${mosquitto_SOURCE_DIR}/common/json_help.c
		$<TARGET_OBJECTS:ctrl_shell>
		$<TARGET_OBJECTS:ctrl_shell_mock>
		$<TARGET_OBJECTS:libmosquitto_mock>
	)
	target_compile_definitions(${TEST_NAME} PRIVATE
		WITH_CTRL_SHELL
	)
	target_include_directories(${TEST_NAME} PRIVATE
		${mosquitto_SOURCE_DIR}
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl
		${mosquitto_SOURCE_DIR}/common
		${mosquitto_SOURCE_DIR}/include
		${mosquitto_SOURCE_DIR}/lib
		${mosquitto_SOURCE_DIR}/test/mock
		${mosquitto_SOURCE_DIR}/test/mock/apps/mosquitto_ctrl
		${mosquitto_SOURCE_DIR}/test/mock/lib
	)
	target_link_libraries(${TEST_NAME} PRIVATE
		LineEditing::LineEditing
		GTest::gmock_main
		pthread_mock
		cjson
		libmosquitto_common
	)
	gtest_discover_tests(${TEST_NAME})
endfunction()

function(add_ctrl_shell_response_bounds_test)
	if(NOT WITH_CTRL_SHELL OR NOT EDITLINE_FOUND)
		return()
	endif()
	set(TEST_NAME ctrl_shell_response_bounds_test)
	add_executable(${TEST_NAME}
		${TEST_NAME}.cpp
		${mosquitto_SOURCE_DIR}/common/json_help.c
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl/ctrl_shell.c
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl/ctrl_shell_broker.c
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl/ctrl_shell_client.c
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl/ctrl_shell_completion_tree.c
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl/ctrl_shell_dynsec.c
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl/ctrl_shell_post_connect.c
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl/ctrl_shell_pre_connect.c
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl/ctrl_shell_printf.c
		$<TARGET_OBJECTS:ctrl_shell_mock>
		$<TARGET_OBJECTS:libmosquitto_mock>
		$<TARGET_OBJECTS:editline_mock>
		$<TARGET_OBJECTS:pthread_mock>
	)
	target_compile_definitions(${TEST_NAME} PRIVATE
		WITH_CTRL_SHELL
		WITH_EDITLINE
	)
	target_include_directories(${TEST_NAME} PRIVATE
		${mosquitto_SOURCE_DIR}
		${mosquitto_SOURCE_DIR}/apps/mosquitto_ctrl
		${mosquitto_SOURCE_DIR}/common
		${mosquitto_SOURCE_DIR}/deps
		${mosquitto_SOURCE_DIR}/include
		${mosquitto_SOURCE_DIR}/lib
		${mosquitto_SOURCE_DIR}/test/mock
		${mosquitto_SOURCE_DIR}/test/mock/apps/mosquitto_ctrl
		${mosquitto_SOURCE_DIR}/test/mock/lib
		${LINEEDITING_INCLUDE_DIRS}
	)
	target_compile_options(${TEST_NAME} PRIVATE
		-fsanitize=address
		-fno-omit-frame-pointer
		-O1
	)
	target_link_options(${TEST_NAME} PRIVATE
		-fsanitize=address
	)
	target_link_libraries(${TEST_NAME} PRIVATE
		GTest::gmock_main
		cjson
	)
	if(WITH_THREADING AND NOT WIN32)
		target_link_libraries(${TEST_NAME} PRIVATE Threads::Threads)
	endif()
	gtest_discover_tests(${TEST_NAME})
endfunction()

if(WITH_TLS)
	add_ctrl_shell_test(ctrl_shell_test)
	add_ctrl_shell_test(ctrl_shell_broker_test)
	add_ctrl_shell_test_real_editline(ctrl_shell_completion_test)
	add_ctrl_shell_test(ctrl_shell_dynsec_test)
	add_ctrl_shell_test(ctrl_shell_help_test)
	add_ctrl_shell_test(ctrl_shell_options_test)
	add_ctrl_shell_test(ctrl_shell_pre_connect_test)
	add_ctrl_shell_response_bounds_test()
endif()

idf_component_register(SRCS "TaskScheduler.cpp"
                       INCLUDE_DIRS "include"
                       REQUIRES freertos esp_common)

target_compile_features(${COMPONENT_LIB} PUBLIC cxx_std_17)

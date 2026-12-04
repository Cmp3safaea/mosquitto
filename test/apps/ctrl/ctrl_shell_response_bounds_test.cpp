/*
Copyright (c) 2022 Cedalo GmbH
*/

/*
 * Spec for the control-shell response overflow.
 *
 * ctrl_shell_print_value() and ctrl_shell_print_label_value() copy response
 * text with vsprintf into a heap buffer of about 200 bytes. These tests drive
 * the real shell: connect, enter broker or dynsec mode, issue the command, and
 * deliver a control response through ctrl_shell__on_message().
 *
 * Build this file with AddressSanitizer (the test target does). A response
 * field longer than the buffer must not write past the allocation. Printing
 * the whole field, truncating it, or rejecting the response are all acceptable.
 * The test is meant to fail while the unbounded copy is still present.
 */

// clang-format off
#include "mosquitto_internal.h" // keep this at the top for `#define uthash_free`
#include "ctrl_shell.h"
#include "ctrl_shell_internal.h"
#include "json_help.h"
// clang-format on
#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <deque>
#include <string>
#include <vector>

#include "ctrl_shell_mock.hpp"
#include "editline_mock.hpp"
#include "libmosquitto_mock.hpp"
#include "pthread_mock.hpp"

#ifndef __SANITIZE_ADDRESS__
#error "ctrl_shell_response_bounds_test must be built with -fsanitize=address"
#endif

extern "C" const char *__asan_default_options(void)
{
	return "detect_leaks=0:halt_on_error=1:abort_on_error=1";
}

/* Referenced from ctrl_shell_client.c on TLS and connect errors. */
extern "C" const char *mosquitto_strerror(int)
{
	return "error";
}

extern "C" const char *mosquitto_reason_string(int)
{
	return "reason";
}

namespace t = testing;

static const size_t kLongField = 400;

static std::string Repeat(char ch, size_t count)
{
	return std::string(count, ch);
}

static std::string ResponseCommand(const char *command, const std::string &data_json)
{
	return std::string("{\"responses\":[{\"command\":\"") + command + "\",\"data\":" + data_json + "}]}";
}

static std::string EmptyData(const char *command)
{
	return ResponseCommand(command, "{}");
}

/* Longest prefix of field that appears in text. */
static size_t LongestPrefix(const std::string &text, const std::string &field)
{
	size_t best = 0;
	size_t limit = field.size();
	if(limit > text.size()){
		limit = text.size();
	}
	for(size_t n = limit; n > best; n--){
		if(text.find(field.substr(0, n)) != std::string::npos){
			best = n;
			break;
		}
	}
	return best;
}

enum class ShellMode {
	Broker,
	Dynsec,
};

class CtrlShellResponseBoundsTest : public ::t::Test
{
public:
	::t::StrictMock<CtrlShellMock> ctrl_shell_mock_{};
	::t::StrictMock<EditLineMock> editline_mock_{};
	::t::StrictMock<LibMosquittoMock> libmosquitto_mock_{};
	::t::StrictMock<PThreadMock> pthread_mock_{};
	LIBMOSQ_CB_connect on_connect_{};
	LIBMOSQ_CB_message on_message_{};
	std::deque<std::string> pending_{};
	std::vector<std::string> outputs_{};
	struct mosquitto *mosq_ = nullptr;

	void SetUp() override
	{
		editline_mock_.reset();
	}

	void ExpectShellIo(void)
	{
		EXPECT_CALL(editline_mock_, rl_bind_key(t::Eq('\t'), t::_));
		EXPECT_CALL(editline_mock_, add_history(t::_)).WillRepeatedly(t::Return(0));
		EXPECT_CALL(editline_mock_, clear_history()).Times(t::AnyNumber());
		EXPECT_CALL(ctrl_shell_mock_, ctrl_shell__output(t::_))
			.WillRepeatedly(t::Invoke([this](const char *s){
				outputs_.emplace_back(s == NULL ? "" : s);
			}));
	}

	void ExpectConnect(struct mosquitto *mosq, const char *host, int port)
	{
		mosq_ = mosq;
		EXPECT_CALL(libmosquitto_mock_, mosquitto_new(t::Eq(nullptr), t::Eq(true), t::Eq(nullptr)))
			.WillOnce(t::Return(mosq));
		EXPECT_CALL(libmosquitto_mock_, mosquitto_int_option(t::Eq(mosq), MOSQ_OPT_PROTOCOL_VERSION, 5));
		EXPECT_CALL(libmosquitto_mock_, mosquitto_subscribe_callback_set(t::Eq(mosq), t::_));
		EXPECT_CALL(libmosquitto_mock_, mosquitto_publish_v5_callback_set(t::Eq(mosq), t::_));
		EXPECT_CALL(libmosquitto_mock_, mosquitto_connect(t::Eq(mosq), t::StrEq(host), port, 60));
		EXPECT_CALL(libmosquitto_mock_, mosquitto_loop_start(t::Eq(mosq)));
		EXPECT_CALL(libmosquitto_mock_, mosquitto_connect_callback_set(t::Eq(mosq), t::A<LIBMOSQ_CB_connect>()))
			.WillRepeatedly(t::SaveArg<1>(&this->on_connect_));
		EXPECT_CALL(libmosquitto_mock_, mosquitto_message_callback_set(t::Eq(mosq), t::A<LIBMOSQ_CB_message>()))
			.WillOnce(t::SaveArg<1>(&this->on_message_));
	}

	void ExpectLines(const char *mode_name, const char *command)
	{
		EXPECT_CALL(editline_mock_, readline(t::StrEq("> ")))
			.WillOnce(t::Return(strdup("connect mqtt://localhost:1883")));

		std::string connected = std::string("mqtt://localhost:1883> ");
		EXPECT_CALL(editline_mock_, readline(t::StrEq(connected)))
			.WillOnce(t::Return(strdup(mode_name)));

		std::string mod_prompt = std::string("mqtt://localhost:1883|") + mode_name + "> ";
		EXPECT_CALL(editline_mock_, readline(t::StrEq(mod_prompt)))
			.WillOnce(t::Return(strdup(command)))
			.WillOnce(t::Return(strdup("exit")));
	}

	void ExpectSubscribe(const char *topic)
	{
		EXPECT_CALL(libmosquitto_mock_, mosquitto_subscribe(t::_, nullptr, t::StrEq(topic), 1))
			.WillOnce(t::Return(0));
	}

	void ExpectPublish(const std::string &request, const std::string &response)
	{
		EXPECT_CALL(libmosquitto_mock_, mosquitto_publish(t::Eq(mosq_), nullptr, t::_, t::_, t::StrEq(request), 1, false))
			.WillOnce(t::Invoke([this, response](){
				this->pending_.push_back(response);
				return 0;
			}));
	}

	void ExpectWaits(void)
	{
		EXPECT_CALL(pthread_mock_, pthread_cond_timedwait(t::_, t::_, t::_))
			.WillOnce(t::Invoke([this](pthread_cond_t *, pthread_mutex_t *, const struct timespec *){
				this->on_connect_(this->mosq_, nullptr, 0);
				data.response_received = true;
				return 0;
			}))
			.WillRepeatedly(t::Invoke([this](pthread_cond_t *, pthread_mutex_t *, const struct timespec *){
				if(!this->pending_.empty()){
					std::string payload = this->pending_.front();
					this->pending_.pop_front();
					mosquitto_message msg{};
					msg.payload = payload.data();
					msg.payloadlen = (int)payload.size();
					this->on_message_(this->mosq_, nullptr, &msg);
				}
				data.response_received = true;
				return 0;
			}));
	}

	void Run(ShellMode mode, const char *command, const std::string &request, const std::string &response)
	{
		mosq_config config{};
		mosquitto mosq{};
		const char host[] = "localhost";
		int port = 1883;

		outputs_.clear();
		pending_.clear();
		config.no_colour = true;

		ExpectShellIo();
		ExpectConnect(&mosq, host, port);
		ExpectWaits();

		if(mode == ShellMode::Broker){
			ExpectLines("broker", command);
			ExpectSubscribe("$CONTROL/broker/v1/response");
			ExpectPublish(request, response);
		}else{
			ExpectLines("dynsec", command);
			ExpectSubscribe("$CONTROL/dynamic-security/v1/response");
			::t::InSequence seq;
			ExpectPublish("{\"commands\":[{\"command\":\"listClients\"}]}", EmptyData("listClients"));
			ExpectPublish("{\"commands\":[{\"command\":\"listGroups\"}]}", EmptyData("listGroups"));
			ExpectPublish("{\"commands\":[{\"command\":\"listRoles\"}]}", EmptyData("listRoles"));
			ExpectPublish(request, response);
		}

		ctrl_shell__main(&config);
		EXPECT_TRUE(pending_.empty());
	}

	void ExpectFieldRendered(const std::string &field)
	{
		ASSERT_FALSE(field.empty());
		bool rejected = false;
		size_t best = 0;
		for(const std::string &out : outputs_){
			if(out.find("Invalid response from broker") != std::string::npos){
				rejected = true;
			}
			size_t n = LongestPrefix(out, field);
			if(n > best){
				best = n;
			}
		}
		if(rejected){
			return;
		}
		/* A fixed ~200 byte buffer that truncates with vsnprintf still keeps
		 * a long prefix. The unbounded vsprintf path is caught by ASan before
		 * this assertion. */
		EXPECT_GE(best, static_cast<size_t>(64))
			<< "response field was not printed in full or as a bounded prefix";
		EXPECT_LE(best, field.size());
	}
};

TEST_F(CtrlShellResponseBoundsTest, BrokerListPluginsShortNameStillPrints)
{
	const char request[] = "{\"commands\":[{\"command\":\"listPlugins\"}]}";
	const std::string response = ResponseCommand("listPlugins",
		"{\"plugins\":[{\"name\":\"plugin1\"}]}");

	Run(ShellMode::Broker, "listPlugins", request, response);

	bool saw = false;
	for(const std::string &out : outputs_){
		if(out.find("plugin1") != std::string::npos){
			saw = true;
		}
	}
	EXPECT_TRUE(saw);
}

TEST_F(CtrlShellResponseBoundsTest, BrokerListPluginsLongPluginName)
{
	const std::string name = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"listPlugins\"}]}";
	const std::string response = ResponseCommand("listPlugins",
		"{\"plugins\":[{\"name\":\"" + name + "\"}]}");

	Run(ShellMode::Broker, "listPlugins", request, response);
	ExpectFieldRendered(name);
}

TEST_F(CtrlShellResponseBoundsTest, BrokerListPluginsLongControlEndpoint)
{
	const std::string endpoint = std::string("$CONTROL/") + Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"listPlugins\"}]}";
	const std::string response = ResponseCommand("listPlugins",
		"{\"plugins\":[{\"name\":\"plugin1\",\"control-endpoints\":[\"" + endpoint + "\"]}]}");

	Run(ShellMode::Broker, "listPlugins", request, response);
	ExpectFieldRendered(endpoint);
}

TEST_F(CtrlShellResponseBoundsTest, BrokerListListenersLongProtocol)
{
	const std::string protocol = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"listListeners\"}]}";
	const std::string response = ResponseCommand("listListeners",
		"{\"listeners\":[{\"port\":1883,\"protocol\":\"" + protocol + "\",\"tls\":false}]}");

	Run(ShellMode::Broker, "listListeners", request, response);
	ExpectFieldRendered(protocol);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetClientLongUsername)
{
	const std::string username = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getClient\",\"username\":\"user\"}]}";
	const std::string response = ResponseCommand("getClient",
		"{\"client\":{\"username\":\"" + username + "\"}}");

	Run(ShellMode::Dynsec, "getClient user", request, response);
	ExpectFieldRendered(username);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetClientLongClientId)
{
	const std::string clientid = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getClient\",\"username\":\"user\"}]}";
	const std::string response = ResponseCommand("getClient",
		"{\"client\":{\"username\":\"user\",\"clientid\":\"" + clientid + "\"}}");

	Run(ShellMode::Dynsec, "getClient user", request, response);
	ExpectFieldRendered(clientid);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetClientLongTextName)
{
	const std::string textname = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getClient\",\"username\":\"user\"}]}";
	const std::string response = ResponseCommand("getClient",
		"{\"client\":{\"username\":\"user\",\"textname\":\"" + textname + "\"}}");

	Run(ShellMode::Dynsec, "getClient user", request, response);
	ExpectFieldRendered(textname);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetClientLongTextDescription)
{
	const std::string desc = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getClient\",\"username\":\"user\"}]}";
	const std::string response = ResponseCommand("getClient",
		"{\"client\":{\"username\":\"user\",\"textdescription\":\"" + desc + "\"}}");

	Run(ShellMode::Dynsec, "getClient user", request, response);
	ExpectFieldRendered(desc);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetClientLongRoleName)
{
	const std::string rolename = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getClient\",\"username\":\"user\"}]}";
	const std::string response = ResponseCommand("getClient",
		"{\"client\":{\"username\":\"user\",\"roles\":[{\"rolename\":\"" + rolename + "\",\"priority\":1}]}}");

	Run(ShellMode::Dynsec, "getClient user", request, response);
	ExpectFieldRendered(rolename);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetClientLongGroupName)
{
	const std::string groupname = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getClient\",\"username\":\"user\"}]}";
	const std::string response = ResponseCommand("getClient",
		"{\"client\":{\"username\":\"user\",\"groups\":[{\"groupname\":\"" + groupname + "\",\"priority\":1}]}}");

	Run(ShellMode::Dynsec, "getClient user", request, response);
	ExpectFieldRendered(groupname);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetClientLongRoleString)
{
	const std::string rolename = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getClient\",\"username\":\"user\"}]}";
	const std::string response = ResponseCommand("getClient",
		"{\"client\":{\"username\":\"user\",\"roles\":[\"" + rolename + "\"]}}");

	Run(ShellMode::Dynsec, "getClient user", request, response);
	ExpectFieldRendered(rolename);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetClientLongPriorityString)
{
	const std::string priority = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getClient\",\"username\":\"user\"}]}";
	const std::string response = ResponseCommand("getClient",
		"{\"client\":{\"username\":\"user\",\"roles\":[{\"rolename\":\"role1\",\"priority\":\"" + priority + "\"}]}}");

	Run(ShellMode::Dynsec, "getClient user", request, response);
	ExpectFieldRendered(priority);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetClientLongPriorityArray)
{
	std::string printed = "[";
	for(int i = 0; i < 120; i++){
		if(i){
			printed += ",";
		}
		printed += "1";
	}
	printed += "]";
	ASSERT_GT(printed.size(), static_cast<size_t>(200));

	const char request[] = "{\"commands\":[{\"command\":\"getClient\",\"username\":\"user\"}]}";
	const std::string response = ResponseCommand("getClient",
		"{\"client\":{\"username\":\"user\",\"roles\":[{\"rolename\":\"role1\",\"priority\":" + printed + "}]}}");

	Run(ShellMode::Dynsec, "getClient user", request, response);
	ExpectFieldRendered(printed);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetGroupLongGroupName)
{
	const std::string groupname = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getGroup\",\"groupname\":\"group\"}]}";
	const std::string response = ResponseCommand("getGroup",
		"{\"group\":{\"groupname\":\"" + groupname + "\"}}");

	Run(ShellMode::Dynsec, "getGroup group", request, response);
	ExpectFieldRendered(groupname);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetGroupLongTextName)
{
	const std::string textname = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getGroup\",\"groupname\":\"group\"}]}";
	const std::string response = ResponseCommand("getGroup",
		"{\"group\":{\"groupname\":\"group\",\"textname\":\"" + textname + "\"}}");

	Run(ShellMode::Dynsec, "getGroup group", request, response);
	ExpectFieldRendered(textname);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetGroupLongTextDescription)
{
	const std::string desc = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getGroup\",\"groupname\":\"group\"}]}";
	const std::string response = ResponseCommand("getGroup",
		"{\"group\":{\"groupname\":\"group\",\"textdescription\":\"" + desc + "\"}}");

	Run(ShellMode::Dynsec, "getGroup group", request, response);
	ExpectFieldRendered(desc);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetGroupLongClientUsername)
{
	const std::string username = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getGroup\",\"groupname\":\"group\"}]}";
	const std::string response = ResponseCommand("getGroup",
		"{\"group\":{\"groupname\":\"group\",\"clients\":[{\"username\":\"" + username + "\"}]}}");

	Run(ShellMode::Dynsec, "getGroup group", request, response);
	ExpectFieldRendered(username);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetRoleLongRoleName)
{
	const std::string rolename = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getRole\",\"rolename\":\"role\"}]}";
	const std::string response = ResponseCommand("getRole",
		"{\"role\":{\"rolename\":\"" + rolename + "\"}}");

	Run(ShellMode::Dynsec, "getRole role", request, response);
	ExpectFieldRendered(rolename);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetRoleLongTextName)
{
	const std::string textname = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getRole\",\"rolename\":\"role\"}]}";
	const std::string response = ResponseCommand("getRole",
		"{\"role\":{\"rolename\":\"role\",\"textname\":\"" + textname + "\"}}");

	Run(ShellMode::Dynsec, "getRole role", request, response);
	ExpectFieldRendered(textname);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetRoleLongTextDescription)
{
	const std::string desc = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getRole\",\"rolename\":\"role\"}]}";
	const std::string response = ResponseCommand("getRole",
		"{\"role\":{\"rolename\":\"role\",\"textdescription\":\"" + desc + "\"}}");

	Run(ShellMode::Dynsec, "getRole role", request, response);
	ExpectFieldRendered(desc);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetRoleLongTopic)
{
	const std::string topic = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getRole\",\"rolename\":\"role\"}]}";
	const std::string response = ResponseCommand("getRole",
		"{\"role\":{\"rolename\":\"role\",\"acls\":[{\"acltype\":\"subscribeLiteral\",\"topic\":\""
		+ topic + "\",\"allow\":true,\"priority\":1}]}}");

	Run(ShellMode::Dynsec, "getRole role", request, response);
	ExpectFieldRendered(topic);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetRoleLongAclType)
{
	const std::string acltype = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getRole\",\"rolename\":\"role\"}]}";
	const std::string response = ResponseCommand("getRole",
		"{\"role\":{\"rolename\":\"role\",\"acls\":[{\"acltype\":\"" + acltype
		+ "\",\"topic\":\"topic\",\"allow\":true,\"priority\":1}]}}");

	Run(ShellMode::Dynsec, "getRole role", request, response);
	ExpectFieldRendered(acltype);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecListClientsLongUsername)
{
	const std::string username = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"listClients\"}]}";
	const std::string response = ResponseCommand("listClients",
		"{\"clients\":[\"" + username + "\"]}");

	Run(ShellMode::Dynsec, "listClients", request, response);
	ExpectFieldRendered(username);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecListGroupsLongGroupName)
{
	const std::string groupname = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"listGroups\"}]}";
	const std::string response = ResponseCommand("listGroups",
		"{\"groups\":[\"" + groupname + "\"]}");

	Run(ShellMode::Dynsec, "listGroups", request, response);
	ExpectFieldRendered(groupname);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecListRolesLongRoleName)
{
	const std::string rolename = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"listRoles\"}]}";
	const std::string response = ResponseCommand("listRoles",
		"{\"roles\":[\"" + rolename + "\"]}");

	Run(ShellMode::Dynsec, "listRoles", request, response);
	ExpectFieldRendered(rolename);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetAnonymousGroupLongName)
{
	const std::string groupname = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getAnonymousGroup\"}]}";
	const std::string response = ResponseCommand("getAnonymousGroup",
		"{\"group\":{\"groupname\":\"" + groupname + "\"}}");

	Run(ShellMode::Dynsec, "getAnonymousGroup", request, response);
	ExpectFieldRendered(groupname);
}

TEST_F(CtrlShellResponseBoundsTest, DynsecGetDefaultAclLongAclType)
{
	const std::string acltype = Repeat('Q', kLongField);
	const char request[] = "{\"commands\":[{\"command\":\"getDefaultACLAccess\"}]}";
	const std::string response = ResponseCommand("getDefaultACLAccess",
		"{\"acls\":[{\"acltype\":\"" + acltype + "\",\"allow\":true}]}");

	Run(ShellMode::Dynsec, "getDefaultACLAccess", request, response);
	ExpectFieldRendered(acltype);
}

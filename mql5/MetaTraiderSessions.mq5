//+------------------------------------------------------------------+
//| MetaTraiderSessions.mq5                                          |
//| Saves broker trading sessions (SymbolInfoSessionTrade) to        |
//| <terminal data folder>\MQL5\Files\metatraider_sessions.json      |
//| for the MetaTraider Python bot. Read-only: places no orders.     |
//| Times in the file are SERVER time.                               |
//+------------------------------------------------------------------+
#property copyright   "MetaTraider"
#property version     "1.00"
#property description "Export trading sessions of Market Watch symbols for MetaTraider"
#property script_show_inputs

input bool InpMarketWatchOnly = true;   // Only symbols from Market Watch

string TwoDigits(const int v)
  {
   return (v < 10 ? "0" : "") + IntegerToString(v);
  }

string HHMM(const datetime t)
  {
   int s = (int)t;
   int h = s / 3600;
   int m = (s % 3600) / 60;
   return TwoDigits(h) + ":" + TwoDigits(m);
  }

string JsonEscape(string s)
  {
   StringReplace(s, "\\", "\\\\");
   StringReplace(s, "\"", "\\\"");
   return s;
  }

void OnStart()
  {
   string days[7] = {"sun", "mon", "tue", "wed", "thu", "fri", "sat"};
   int total = SymbolsTotal(InpMarketWatchOnly);
   datetime srv = TimeTradeServer();
   datetime gmt = TimeGMT();

   string json = "{\n";
   json += "  \"format\": 1,\n";
   json += "  \"generated_server\": \"" + TimeToString(srv, TIME_DATE | TIME_SECONDS) + "\",\n";
   json += "  \"generated_gmt\": \"" + TimeToString(gmt, TIME_DATE | TIME_SECONDS) + "\",\n";
   json += "  \"server_gmt_offset_min\": " + IntegerToString((int)((srv - gmt) / 60)) + ",\n";
   json += "  \"server\": \"" + JsonEscape(AccountInfoString(ACCOUNT_SERVER)) + "\",\n";
   json += "  \"symbols\": {\n";

   for(int k = 0; k < total; k++)
     {
      string sym = SymbolName(k, InpMarketWatchOnly);
      json += "    \"" + JsonEscape(sym) + "\": {";
      for(int d = 0; d < 7; d++)
        {
         json += "\"" + days[d] + "\": [";
         datetime from = 0, to = 0;
         uint i = 0;
         bool first = true;
         while(SymbolInfoSessionTrade(sym, (ENUM_DAY_OF_WEEK)d, i, from, to))
           {
            if(!first)
               json += ", ";
            json += "[\"" + HHMM(from) + "\", \"" + HHMM(to) + "\"]";
            first = false;
            i++;
           }
         json += "]";
         if(d < 6)
            json += ", ";
        }
      json += "}";
      if(k < total - 1)
         json += ",";
      json += "\n";
     }
   json += "  }\n}\n";

   int h = FileOpen("metatraider_sessions.json", FILE_WRITE | FILE_TXT | FILE_ANSI);
   if(h == INVALID_HANDLE)
     {
      Print("MetaTraider: cannot create file, error ", GetLastError());
      Alert("MetaTraider: cannot create metatraider_sessions.json, error ", GetLastError());
      return;
     }
   FileWriteString(h, json);
   FileClose(h);

   string path = TerminalInfoString(TERMINAL_DATA_PATH) + "\\MQL5\\Files\\metatraider_sessions.json";
   Print("MetaTraider: sessions saved for ", total, " symbols: ", path);
   Alert("MetaTraider: sessions saved for ", total, " symbols\n", path);
  }
//+------------------------------------------------------------------+

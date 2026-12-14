PACKAGE BODY PKG_NUMWORDS IS
 /*------------------------------------------------------------------------*l
 /*====================== NUMBER TO WORD ARABIC ===========================*/
 /*------------------------------------------------------------------------*/
 FUNCTION nmbtwrda(amount number,
 cur_nam varchar2,
 cur_dec varchar2) RETURN varchar2 IS
 -----------------------------------------------------
 word_numb varchar2(170);
 word_numb1 varchar2(70);
 milliar_amt number(3);
 million_amt number(3);
 thousand_amt number(3);
 hundred_amt number(3);
 fraction_amt number(3);
 char_amt varchar2(16);
 sw number(1) := 0;
 words_char varchar2(15);
 conv_amt number(3);
 -----------------------------------------------------
 BEGIN
 char_amt := ltrim(replace(to_char(amount,'099999999999.999'),'-',''));
 milliar_amt := to_number(substr((char_amt),1,3));
 million_amt := to_number(substr((char_amt),4,3));
 thousand_amt := to_number(substr((char_amt),7,3));
 hundred_amt := to_number(substr((char_amt),10,3));
 fraction_amt := to_number(substr((char_amt),14,3));
 --------------------------------------------------------------------------------
 word_numb := 'فقط';
 if milliar_amt > 0 then
 sw := 1;
 if milliar_amt = 1 then
 word_numb1 := 'مليار';
 end if;
 if milliar_amt = 2 then
 word_numb1 := 'إثنان مليار';
 end if;
 if milliar_amt > 2 then
 conv_amt := milliar_amt;
 word_numb1 := fnc_conv_amt_a(conv_amt);
 word_numb := word_numb||' '||word_numb1;
 if milliar_amt < 11 then
 word_numb1 := 'مليارات';
 else
 word_numb1 := 'مليار';
 end if;
 end if;
 word_numb := word_numb||' '||word_numb1;
 end if;
 ----------------------------------------------------------------
 if million_amt > 0 then
 if sw = 1 then
 word_numb := word_numb||' '||'و';
 else
 sw := 1;
 end if;
 if million_amt = 1 then
 word_numb1 := 'مليون';
 end if;
 if million_amt = 2 then
 word_numb1 := 'إثنان مليون';
 end if;
 if million_amt > 2 then
 conv_amt := million_amt;
 word_numb1 := fnc_conv_amt_a(conv_amt);
 word_numb := word_numb||' '||word_numb1;
 if million_amt < 11 then
 word_numb1 := 'ملايين';
 else
 word_numb1 := 'مليون';
 end if;
 end if;
 word_numb := word_numb||' '||word_numb1;
 end if;
 ----------------------------------------------------------------
 if thousand_amt > 0 then
 if sw = 1 then
 word_numb := word_numb||' '||'و';
 else
 sw := 1;
 end if;
 if thousand_amt = 1 then
 word_numb1 := 'ألف';
 end if;
 if thousand_amt = 2 then
 word_numb1 := 'ألفان';
 end if;
 if thousand_amt > 2 then
 conv_amt := thousand_amt;
 word_numb1 := fnc_conv_amt_a(conv_amt);
 word_numb := word_numb||' '||word_numb1;
 if thousand_amt < 11 then
 word_numb1 := 'آلاف';
 else
 word_numb1 := 'ألف';
 end if;
 end if;
 word_numb := word_numb||' '||word_numb1;
 end if;
 ----------------------------------------------------------------
 if hundred_amt > 0 then
 if sw = 1 then
 word_numb := word_numb||' '||'و';
 else
 sw := 1;
 end if;
 conv_amt := hundred_amt;
 word_numb1 := fnc_conv_amt_a(conv_amt);
 word_numb := word_numb||' '||word_numb1;
 end if;
 ----------------------------------------------------------------
 if fraction_amt > 0 then
 if to_number(substr(char_amt,1,12)) > 0 then
 word_numb := word_numb||' '||'و';
 end if;
 if cur_dec = 2 then
 word_numb1 := '('||substr((char_amt),14,2);
 word_numb := word_numb||' '||word_numb1||' /100'||')';
 else
 word_numb1 := '('||to_char(fraction_amt);
 word_numb := word_numb||' '||word_numb1||' /1000'||')';
 end if;
 end if;
 ----------------------------------------------------------------
 word_numb := word_numb||' '||cur_nam;
 return '('||word_numb||')';
 end nmbtwrda;
 /*========================================================================*/
 FUNCTION fnc_conv_amt_a(conv_amt number) RETURN varchar2 IS
 -----------------------------------------------------
 hundredth number(1) := 0;
 tenth number(1) := 0;
 odds number(1) := 0;
 -----------------------------------------------------
 word_numb varchar2(60);
 word_numb1 varchar2(20);
 char_amt varchar2(3);
 -----------------------------------------------------
 begin
 char_amt := ltrim(replace(to_char(conv_amt,'099'),'-',''));
 hundredth := to_number(substr((char_amt),1,1));
 tenth := to_number(substr((char_amt),2,1));
 odds := to_number(substr((char_amt),3,1));
 -----------------------------------------------------
 if hundredth > 0 then
 word_numb := fnc_hundredth_a(hundredth);
 end if;
 if tenth = 1 then
 word_numb1 := fnc_tenth_odds_a(hundredth, odds);
 word_numb := word_numb||' '||word_numb1;
 else
 if odds > 0 then
 word_numb1 := fnc_odds_a(hundredth, odds);
 word_numb := word_numb||' '||word_numb1;
 end if;
 if tenth > 1 then
 word_numb1 := fnc_tenth_a(hundredth, tenth, odds);
 word_numb := word_numb||' '||word_numb1;
 end if;
 end if;
 -----------------------------------------------------
 return word_numb;
 end fnc_conv_amt_a;
 /*========================================================================*/
 FUNCTION fnc_hundredth_a(hundredth number) RETURN varchar2 IS
 --------------------------------------------------------
 word_char varchar2(20);
 --------------------------------------------------------
 BEGIN
 if hundredth = 1 then
 word_char := 'مائة';
 end if;
 if hundredth = 2 then
 word_char := 'مائتان';
 end if;
 if hundredth = 3 then
 word_char := 'ثلاثمائة';
 end if;
 if hundredth = 4 then
 word_char := 'أربعمائة';
 end if;
 if hundredth = 5 then
 word_char := 'خمسمائة';
 end if;
 if hundredth = 6 then
 word_char := 'ستمائة';
 end if;
 if hundredth = 7 then
 word_char := 'سبعمائة';
 end if;
 if hundredth = 8 then
 word_char := 'ثمانمائة';
 end if;
 if hundredth = 9 then
 word_char := 'تسعمائة';
 end if;
 --------------------------------------------------------
 return word_char;
 end fnc_hundredth_a;
 /*========================================================================*/
 FUNCTION fnc_tenth_a(hundredth number,
 tenth number,
 odds number) RETURN varchar2 IS
 --------------------------------------------------------
 word_char varchar2(20);
 word_char1 varchar2(15);
 --------------------------------------------------------
 BEGIN
 if (odds > 0) or (hundredth > 0) then
 word_char := 'و';
 end if;
 if tenth = 2 then
 word_char1 := 'عشرون';
 end if;
 if tenth = 3 then
 word_char1 := 'ثلاثون';
 end if;
 if tenth = 4 then
 word_char1 := 'أربعون';
 end if;
 if tenth = 5 then
 word_char1 := 'خمسون';
 end if;
 if tenth = 6 then
 word_char1 := 'ستون';
 end if;
 if tenth = 7 then
 word_char1 := 'سبعون';
 end if;
 if tenth = 8 then
 word_char1 := 'ثمانون';
 end if;
 if tenth = 9 then
 word_char1 := 'تسعون';
 end if;
 --------------------------------------------------------
 word_char := word_char||' '||word_char1;
 return word_char;
 end fnc_tenth_a;
 /*========================================================================*/
 FUNCTION fnc_tenth_odds_a(hundredth number,
 odds number) RETURN varchar2 IS
 --------------------------------------------------------
 word_char varchar2(20);
 word_char1 varchar2(15);
 --------------------------------------------------------
 BEGIN
 if hundredth > 0 then
 word_char := 'و';
 end if;
 if odds = 0 then
 word_char1 := 'عشرة';
 end if;
 if odds = 1 then
 word_char1 := 'أحد عشر';
 end if;
 if odds = 2 then
 word_char1 := 'إثنى عشر';
 end if;
 if odds = 3 then
 word_char1 := 'ثلاثة عشر';
 end if;
 if odds = 4 then
 word_char1 := 'أربعة عشر';
 end if;
 if odds = 5 then
 word_char1 := 'خمسة عشر';
 end if;
 if odds = 6 then
 word_char1 := 'ستة عشر';
 end if;
 if odds = 7 then
 word_char1 := 'سبعة عشر';
 end if;
 if odds = 8 then
 word_char1 := 'ثمانية عشر';
 end if;
 if odds = 9 then
 word_char1 := 'تسعة عشر';
 end if;
 --------------------------------------------------------
 word_char := word_char||' '||word_char1;
 return word_char;
 end fnc_tenth_odds_a;
 /*========================================================================*/
 FUNCTION fnc_odds_a(hundredth number,
 odds number) RETURN varchar2 IS
 --------------------------------------------------------
 word_char varchar2(20);
 word_char1 varchar2(15);
 --------------------------------------------------------
 BEGIN
 if hundredth > 0 then
 word_char := 'و';
 end if;
 if odds = 1 then
 word_char1 := 'واحد';
 end if;
 if odds = 2 then
 word_char1 := 'إثنان';
 end if;
 if odds = 3 then
 word_char1 := 'ثلاثة';
 end if;
 if odds = 4 then
 word_char1 := 'أربعة';
 end if;
 if odds = 5 then
 word_char1 := 'خمسة';
 end if;
 if odds = 6 then
 word_char1 := 'ستة';
 end if;
 if odds = 7 then
 word_char1 := 'سبعة';
 end if;
 if odds = 8 then
 word_char1 := 'ثمانية';
 end if;
 if odds = 9 then
 word_char1 := 'تسعة';
 end if;
 --------------------------------------------------------
 word_char := word_char||' '||word_char1;
 return word_char;
 end fnc_odds_a;
 /*------------------------------------------------------------------------*l
 /*===================== NUMBER TO WORD ENGLISH ===========================*/
 /*------------------------------------------------------------------------*/
 FUNCTION nmbtwrde(amount number,
 cur_nam varchar2,
 cur_dec varchar2) RETURN varchar2 IS
 -----------------------------------------------------
 word_numb varchar2(170);
 word_numb1 varchar2(70);
 milliar_amt number(3);
 million_amt number(3);
 thousand_amt number(3);
 hundred_amt number(3);
 -- TENTH_amt NUMBER(3);
 fraction_amt number(3);
 -----------------------------------------------------
 char_amt varchar2(16);
 sw number(1) := 0;
 words_char varchar2(15);
 conv_amt number(3);
 -----------------------------------------------------
 BEGIN
 char_amt := ltrim(replace(to_char(amount,'099999999999.999'),'-',''));
 milliar_amt := to_number(substr((char_amt),1,3));
 million_amt := to_number(substr((char_amt),4,3));
 thousand_amt := to_number(substr((char_amt),7,3));
 hundred_amt := to_number(substr((char_amt),10,3));
 -- TENTH_amt := to_number(substr((char_amt),14,3));
 fraction_amt := to_number(substr((char_amt),14,3));
 --------------------------------------------------------------------------------
 -- word_numb := 'Only';
 if milliar_amt > 0 then
 sw := 1;
 if milliar_amt = 1 then
 word_numb1 := 'One Milliar';
 end if;
 if milliar_amt > 1 then
 conv_amt := milliar_amt;
 word_numb1 := fnc_conv_amt_e(conv_amt);
 word_numb := word_numb||' '||word_numb1;
 if milliar_amt < 11 then
 word_numb1 := 'Milliar';
 else
 word_numb1 := 'Milliar';
 end if;
 end if;
 word_numb := word_numb||' '||word_numb1;
 end if;
 ----------------------------------------------------------------
 if million_amt > 0 then
 if sw = 1 then
 word_numb := word_numb||' '||'&';
 else
 sw := 1;
 end if;
 if million_amt = 1 then
 word_numb1 := 'One Million';
 end if;
 if million_amt > 1 then
 conv_amt := million_amt;
 word_numb1 := fnc_conv_amt_e(conv_amt);
 word_numb := word_numb||' '||word_numb1;
 if million_amt < 11 then
 word_numb1 := 'Million';
 else
 word_numb1 := 'Million';
 end if;
 end if;
 word_numb := word_numb||' '||word_numb1;
 end if;
 ----------------------------------------------------------------
 if thousand_amt > 0 then
 if sw = 1 then
 word_numb := word_numb||' '||'&';
 else
 sw := 1;
 end if;
 if thousand_amt = 1 then
 word_numb1 := 'One Thousand';
 end if;
 if thousand_amt > 1 then
 conv_amt := thousand_amt;
 word_numb1 := fnc_conv_amt_e(conv_amt);
 word_numb := word_numb||' '||word_numb1;
 if thousand_amt < 11 then
 word_numb1 := 'Thousand';
 else
 word_numb1 := 'Thousand';
 end if;
 end if;
 word_numb := word_numb||' '||word_numb1;
 end if;
 ----------------------------------------------------------------
 if hundred_amt > 0 then
 if sw = 1 then
 word_numb := word_numb||' '||'&';
 else
 sw := 1;
 end if;
 conv_amt := hundred_amt;
 word_numb1 := fnc_conv_amt_e(conv_amt);
 word_numb := word_numb||' '||word_numb1;
 end if;
 ----------------------------------------------------------------
 if fraction_amt > 0 then
 if to_number(substr(char_amt,1,12)) > 0 then
 word_numb := word_numb||' '||'&';
 end if;
 if cur_dec = 2 then
 word_numb1 := '('||substr((char_amt),14,2);
 word_numb := word_numb||' '||word_numb1||' /100'||')';
 else
 word_numb1 := '('||to_char(fraction_amt);
 word_numb := word_numb||' '||word_numb1||' /1000'||')';
 end if;
 end if;
 ----------------------------------------------------------------
 word_numb := word_numb||' '||cur_nam;
 return word_numb;
 end nmbtwrde;
 /*========================================================================*/
 FUNCTION fnc_conv_amt_e(conv_amt number) RETURN varchar2 IS
 -----------------------------------------------------
 hundredth number(1) := 0;
 tenth number(1) := 0;
 odds number(1) := 0;
 -----------------------------------------------------
 word_numb varchar2(60);
 word_numb1 varchar2(20);
 char_amt varchar2(3);
 -----------------------------------------------------
 begin
 char_amt := ltrim(replace(to_char(conv_amt,'099'),'-',''));
 hundredth := to_number(substr((char_amt),1,1));
 tenth := to_number(substr((char_amt),2,1));
 odds := to_number(substr((char_amt),3,1));
 -----------------------------------------------------
 if hundredth > 0 then
 word_numb := fnc_hundredth_e(hundredth);
 end if;
 if tenth = 1 then
 word_numb1 := fnc_tenth_odds_e(hundredth, odds);
 word_numb := word_numb||' '||word_numb1;
 else
 if tenth > 1 then
 word_numb1 := fnc_tenth_e(hundredth,tenth,odds);
 word_numb := word_numb||' '||word_numb1;
 end if;
 if odds > 0 then
 word_numb1 := fnc_odds_e(hundredth, odds);
 word_numb := word_numb||' '||word_numb1;
 end if;
 end if;
 -----------------------------------------------------
 return word_numb;
 end fnc_conv_amt_e;
 /*========================================================================*/
 FUNCTION fnc_hundredth_e(hundredth number) RETURN varchar2 IS
 --------------------------------------------------------
 word_char varchar2(20);
 --------------------------------------------------------
 BEGIN
 if hundredth = 1 then
 word_char := 'One Hundred';
 end if;
 if hundredth = 2 then
 word_char := 'Two Hundred';
 end if;
 if hundredth = 3 then
 word_char := 'Three Hundred';
 end if;
 if hundredth = 4 then
 word_char := 'Four Hundred';
 end if;
 if hundredth = 5 then
 word_char := 'Five Hundred';
 end if;
 if hundredth = 6 then
 word_char := 'Six Hundred';
 end if;
 if hundredth = 7 then
 word_char := 'Seven Hundred';
 end if;
 if hundredth = 8 then
 word_char := 'Eight Hundred';
 end if;
 if hundredth = 9 then
 word_char := 'Nine Hundred';
 end if;
 --------------------------------------------------------
 return word_char;
 end fnc_hundredth_e;
 /*========================================================================*/
 FUNCTION fnc_tenth_e(hundredth number,
 tenth number,
 odds number) RETURN varchar2 IS
 --------------------------------------------------------
 word_char varchar2(20);
 word_char1 varchar2(15);
 --------------------------------------------------------
 BEGIN
 /*
 if (odds > 0) or (hundredth > 0) then
 word_char := '&';
 end if;
 */
 if tenth = 2 then
 word_char1 := 'Twenty';
 end if;
 if tenth = 3 then
 word_char1 := 'Thirty';
 end if;
 if tenth = 4 then
 word_char1 := 'Fourty';
 end if;
 if tenth = 5 then
 word_char1 := 'Fifty';
 end if;
 if tenth = 6 then
 word_char1 := 'Sixty';
 end if;
 if tenth = 7 then
 word_char1 := 'Seventy';
 end if;
 if tenth = 8 then
 word_char1 := 'Eighty';
 end if;
 if tenth = 9 then
 word_char1 := 'Ninty';
 end if;
 --------------------------------------------------------
 word_char := word_char||' '||word_char1;
 return word_char;
 end fnc_tenth_e;
 /*========================================================================*/
 FUNCTION fnc_tenth_odds_e(hundredth number,
 odds number) RETURN varchar2 IS
 --------------------------------------------------------
 word_char varchar2(20);
 word_char1 varchar2(15);
 --------------------------------------------------------
 BEGIN
 -- if hundredth > 0 then
 -- word_char := '&';
 -- end if;
 if odds = 0 then
 word_char1 := 'Ten';
 end if;
 if odds = 1 then
 word_char1 := 'Eleven';
 end if;
 if odds = 2 then
 word_char1 := 'Twelve';
 end if;
 if odds = 3 then
 word_char1 := 'Thirteen';
 end if;
 if odds = 4 then
 word_char1 := 'Fourteen';
 end if;
 if odds = 5 then
 word_char1 := 'Fifteen';
 end if;
 if odds = 6 then
 word_char1 := 'Sixteen';
 end if;
 if odds = 7 then
 word_char1 := 'Seventeen';
 end if;
 if odds = 8 then
 word_char1 := 'Eighteen';
 end if;
 if odds = 9 then
 word_char1 := 'Ninteen';
 end if;
 --------------------------------------------------------
 word_char := word_char||' '||word_char1;
 return word_char;
 end fnc_tenth_odds_e;
 /*========================================================================*/
 FUNCTION fnc_odds_e(hundredth number,
 odds number) RETURN varchar2 IS
 --------------------------------------------------------
 word_char varchar2(20);
 word_char1 varchar2(15);
 --------------------------------------------------------
 BEGIN
 -- if hundredth > 0 then
 -- word_char := '&';
 -- end if;
 if odds = 1 then
 word_char1 := 'One';
 end if;
 if odds = 2 then
 word_char1 := 'Two';
 end if;
 if odds = 3 then
 word_char1 := 'Three';
 end if;
 if odds = 4 then
 word_char1 := 'Four';
 end if;
 if odds = 5 then
 word_char1 := 'Five';
 end if;
 if odds = 6 then
 word_char1 := 'Six';
 end if;
 if odds = 7 then
 word_char1 := 'Seven';
 end if;
 if odds = 8 then
 word_char1 := 'Eight';
 end if;
 if odds = 9 then
 word_char1 := 'Nine';
 end if;
 --------------------------------------------------------
 word_char := word_char||' '||word_char1;
 return word_char;
 end fnc_odds_e;
 /*========================================================================*/
 END PKG_NUMWORDS;
